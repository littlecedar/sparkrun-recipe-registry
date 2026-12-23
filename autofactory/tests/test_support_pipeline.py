"""Unit tests for the support-track pipeline: actions, evidence, gates and boot lease."""

from __future__ import annotations

import json
from pathlib import Path
import shlex
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from autofactory.autonomy import resolve_owner_gates
from autofactory.config import (
    GitHubConfig,
    OmpConfig,
    OmpStageBudget,
    PathsConfig,
    SchedulerConfig,
    SparkrunConfig,
    TroubleshootingConfig,
)
from autofactory.db import FactoryDB
from autofactory.executor import ExecutionResult, PreflightResult
from autofactory.fleet import PortConflict, SnapshotCheckResult
from autofactory.leases import LeaseManager
from autofactory.models import (
    ConflictError,
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    LeasePurpose,
    RunnerKind,
    Stage,
    Track,
)
from autofactory.omp_runner import OmpRunner, OmpRunResult
import autofactory.pipeline.support as support_mod
from autofactory.pipeline.support import (
    MEMORY_GROWTH_ENGRAM_BYTES_PER_TOKEN,
    MEMORY_GROWTH_RECIPE,
    PAUSE_REQUEUE_REASON,
    SupportStageError,
    _apply_backlog,
    _apply_research,
    _apply_verifying,
    _BootOutcome,
    _memory_growth_admission,
    _memory_growth_cap_verdict,
    _memory_growth_rank_stats,
    _memory_growth_serve_cached,
    _memory_growth_serve_log,
    _memory_growth_validity,
    _run_support_boot,
    clear_deploy_prerequisites,
    run_support_stage,
)
from autofactory.scheduler import FactoryScheduler
from tests.support import make_test_fleet_config
from tests.test_workspace import (
    _git,
    _init_bare_and_source,
    _write_fake_sparkrun,
    _write_host_check_sparkrun,
)
from autofactory.workspace import IsolatedWorkspace, PublishedPR, WorkspaceError


def _make_scripted_omp(
    path: Path,
    response_obj: dict,
    *,
    write_recipe: tuple[str, str] | None = None,
    capture_prompt: Path | None = None,
) -> Path:
    event = json.dumps(
        {
            "type": "result",
            "text": json.dumps(response_obj),
            "usage": {"input_tokens": 50, "output_tokens": 25, "cost_usd": 0.01},
        }
    )
    write_snippet = ""
    if capture_prompt is not None:
        # OmpRunner feeds the stage prompt on stdin; argv carries flags only.
        write_snippet += f'cat > {shlex.quote(str(capture_prompt))}\n'
    if write_recipe is not None:
        rel, body = write_recipe
        write_snippet = (
            f'mkdir -p "$(dirname "{rel}")"\n'
            f"cat <<'EOF' > \"{rel}\"\n{body}\nEOF\n"
        )
    path.write_text(
        "#!/bin/sh\n" + write_snippet + f"printf '%s\\n' {shlex.quote(event)}\nexit 0\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _cfg(tmp: Path, *, sparkrun_bin: str = "sparkrun", gh_bin: str = "gh") -> SimpleNamespace:
    paths = SimpleNamespace(
        repo_dir=tmp / "repo",
        state_dir=tmp / "state",
        workspaces_dir=tmp / "state" / "workspaces",
        receipts_dir=tmp / "state" / "receipts",
        sessions_dir=tmp / "state" / "sessions",
    )
    app = SimpleNamespace(
        paths=paths,
        omp=OmpConfig(
            binary="omp",
            default_model="@task",
            stages={"fit": OmpStageBudget(model="@task", max_cost_usd=0.25, max_time_s=42)},
        ),
        scheduler=SchedulerConfig(),
        sparkrun=SparkrunConfig(binary=sparkrun_bin, home_override=None),
        github=GitHubConfig(gh_binary=gh_bin),
        troubleshooting=TroubleshootingConfig(),
    )
    return SimpleNamespace(app=app, fleet=make_test_fleet_config())


class _RecordingBootExecutor:
    """An executor that records placement and reports a healthy clean teardown."""

    def __init__(self) -> None:
        self.seen_nodes: list[tuple[str, ...]] = []
        self.seen_opts: list[tuple[str, ...]] = []

    def execute(self, req):
        self.seen_nodes.append(tuple(node.node_id for node in req.target_nodes))
        self.seen_opts.append(tuple(req.sparkrun_opts))
        return ExecutionResult(
            run_id=req.run_id,
            status="healthy",
            task_id="task-support",
            teardown_clean=True,
            oom_verdict="clean",
            watchdog=SimpleNamespace(verdict="healthy", elapsed_s=42.0),
            harvested_files=(),
        )


class _StubPortBootExecutor(_RecordingBootExecutor):
    """A boot executor that carries the SSH transport the placement probe uses."""

    _transport = mock.Mock()


class SupportPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.repo = self.tmp / "repo"
        (self.repo / "recipes" / "explore").mkdir(parents=True)
        (self.repo / "README.md").write_text("# Registry\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _running(self, stage: Stage = Stage.BACKLOG, **kwargs):
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title=f"Support {stage.value}",
            track=Track.SUPPORT,
            stage=stage,
            **kwargs,
        )
        return self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )

    def _run(
        self,
        cfg,
        item,
        payload,
        *,
        write_recipe=None,
        lease_manager=None,
        executor=None,
        is_paused=None,
        asset_probe=None,
    ):
        omp = OmpRunner(omp_bin=str(_make_scripted_omp(self.tmp / "omp", payload, write_recipe=write_recipe)))
        return run_support_stage(
            self.db,
            cfg,
            omp,
            item,
            lease_manager=lease_manager,
            executor=executor,
            is_paused=is_paused,
            asset_probe=asset_probe,
            repo_dir=Path(cfg.app.paths.repo_dir),
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )

    def _add_spend(self, item, stage: Stage, n: int, cost_usd: float):
        """One finished stage run that spent money in the item's episode."""
        run = self.db.create_stage_run(
            item_id=item.id, stage=stage, attempt=n, runner_kind=RunnerKind.OMP
        )
        return self.db.finish_stage_run(run.id, status="failed", cost_usd=cost_usd)

    def test_backlog_plan_advances_to_researching(self) -> None:
        cfg = _cfg(self.tmp)
        item = self._running(Stage.BACKLOG)
        res = self._run(
            cfg,
            item,
            {
                "action": "dispatch",
                "next_stage": "researching",
                "plan": "Read the pinned vendor tree and name the failing symbol.",
                "acceptance": ["a cited finding names the symbol"],
                "reason": "the notes stop at the error",
            },
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.RESEARCHING, ItemStatus.QUEUED))
        self.assertIn("plan", updated.spec["support"])
        runs = self.db.list_stage_runs(item_id=item.id)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].status, "succeeded")

    def test_turn_superseded_mid_flight_discards_its_payload_and_run(self) -> None:
        """A support turn whose run the item left must not apply its payload."""
        cfg = _cfg(self.tmp)
        item = self._running(Stage.BACKLOG)
        real_run_stage = OmpRunner.run_stage

        def run_stage_then_move(omp_self, *args, **kwargs):
            res = real_run_stage(omp_self, *args, **kwargs)
            # The item was requeued and re-dispatched while the omp turn ran.
            self.db.transition_item(
                item.id, to_status=ItemStatus.QUEUED, expected_status=ItemStatus.RUNNING
            )
            self.db.transition_item(
                item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
            )
            self.db.create_stage_run(
                item_id=item.id,
                stage=Stage.BACKLOG,
                attempt=2,
                runner_kind=RunnerKind.OMP,
            )
            return res

        with mock.patch.object(OmpRunner, "run_stage", run_stage_then_move):
            res = self._run(
                cfg,
                item,
                {
                    "action": "dispatch",
                    "next_stage": "researching",
                    "plan": "Read the pinned vendor tree and name the failing symbol.",
                    "acceptance": ["a cited finding names the symbol"],
                    "reason": "the notes stop at the error",
                },
            )
        self.assertTrue(res.ok)
        self.assertEqual(res.exec_status, "superseded")
        self.assertEqual(res.error_class, "superseded_turn")
        current = self.db.get_item(item.id)
        self.assertEqual((current.stage, current.status), (Stage.BACKLOG, ItemStatus.RUNNING))
        self.assertEqual(
            [r.status for r in self.db.list_stage_runs(item_id=item.id)],
            ["interrupted", "running"],
        )

    def test_ask_owner_opens_one_owner_card_without_a_second_turn(self) -> None:
        cfg = _cfg(self.tmp)
        item = self._running(Stage.BACKLOG)
        res = self._run(
            cfg,
            item,
            {
                "action": "ask_owner",
                "plan": "Pull the gated 41 GiB checkpoint for the quartet lane.",
                "acceptance": [
                    "download the checkpoint (~$0 incremental)",
                    "orange-defer the quartet lane",
                ],
                "boundary": "spend",
                "question": "May the factory pull the gated 41 GiB checkpoint?",
                "why": "a gated checkpoint download needs owner acceptance",
                "on_approval": "pull the checkpoint and queue the quartet boot",
                "cost_usd": 0.0,
                "duration_h": 3.0,
                "reason": "the lane needs the gated checkpoint",
            },
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual(updated.status, ItemStatus.AWAITING_APPROVAL)
        gates_list = self.db.list_gates(item_id=item.id)
        self.assertEqual(len(gates_list), 1)
        gate = gates_list[0]
        # An owner card, never a technical/failure card.
        from autofactory import gates as gate_helpers

        self.assertEqual(gate_helpers.classify_gate(gate), "owner")
        self.assertEqual(gate.details["boundary"], "spend")
        self.assertEqual(
            gate.details["question"], "May the factory pull the gated 41 GiB checkpoint?"
        )
        self.assertEqual(gate.details["why"], "a gated checkpoint download needs owner acceptance")
        self.assertEqual(
            gate.details["on_approval"], "pull the checkpoint and queue the quartet boot"
        )
        self.assertEqual(gate.details["duration_h"], 3.0)
        self.assertEqual(gate.details["agent_options"][0], "download the checkpoint (~$0 incremental)")
        self.assertEqual(len(self.db.list_stage_runs(item_id=item.id)), 1)

    def test_download_build_escalation_stays_technical_not_an_owner_card(self) -> None:
        from autofactory import gates as gate_helpers

        cfg = _cfg(self.tmp)
        item = self._running(Stage.RESEARCHING)
        payload = {
            "findings": "the boot needs a real image and checkpoint",
            "sources": ["https://example.com/evidence"],
            "conclusion": "the asset steps are the next turn",
            "escalation": {
                "kind": "spend",
                "question": "approve the asset steps?",
                "options": ["approve"],
                "requirements": [
                    {"kind": "download", "summary": "hf download Org/Model@abc123"},
                    {
                        "kind": "build",
                        "summary": "build and push ghcr.io/org/image:tag",
                    },
                ],
            },
            "reason": "the assets are not in place",
        }
        res = self._run(cfg, item, payload)
        self.assertTrue(res.ok, res.error)
        gate = self.db.list_gates(item_id=item.id)[0]
        # Requirement kinds still decide the question's kind (build, not spend);
        # an auto-approvable class never becomes an owner inbox row.
        self.assertIs(gate.gate_type, GateType.FAILURE_TRIAGE)
        self.assertEqual(gate_helpers.classify_gate(gate), "technical")
        self.assertEqual(gate.details["decision_kind"], "build")
        self.assertNotIn("boundary", gate.details)
        self.assertNotIn("requires_owner_authority", gate.details)
        self.assertEqual(
            [req["kind"] for req in gate.details["requirements"]],
            ["download", "build"],
        )
        self.assertIsNot(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)
        # Mutation control: forcing an asset escalation into the owner path is
        # refused by the three-kind boundary guard.
        other = self._running(Stage.RESEARCHING)
        from autofactory.models import GateViolationError

        with mock.patch.object(gate_helpers, "escalation_is_owner", return_value=True):
            with self.assertRaises(GateViolationError):
                self._run(cfg, other, json.loads(json.dumps(payload)))
        self.assertEqual(self.db.list_gates(item_id=other.id), [])

    def test_support_escalation_kinds_gate_with_decision_kind(self) -> None:
        cfg = _cfg(self.tmp)
        cases = (
            ("license", GateType.LICENSE_UNLOCK, "license"),
            ("spend", GateType.FAILURE_TRIAGE, "spend"),
            ("external_access", GateType.FAILURE_TRIAGE, "license"),
        )
        for kind, expected_gate, expected_kind in cases:
            with self.subTest(kind=kind):
                item = self._running(Stage.RESEARCHING)
                res = self._run(
                    cfg,
                    item,
                    {
                        "findings": f"evidence for {kind}",
                        "sources": ["https://example.com/evidence"],
                        "conclusion": "the operator must decide",
                        "reason": f"{kind} is an operator decision",
                        "escalation": {
                            "kind": kind,
                            "question": f"approve {kind}?",
                            "options": ["yes", "no"],
                        },
                    },
                )
                self.assertTrue(res.ok, res.error)
                gates = self.db.list_gates(item_id=item.id)
                self.assertEqual([g.gate_type for g in gates], [expected_gate])
                self.assertEqual(gates[0].details["decision_kind"], expected_kind)

    def test_strategy_is_not_an_escalation_kind(self) -> None:
        cfg = _cfg(self.tmp)
        item = self._running(Stage.RESEARCHING)
        res = self._run(
            cfg,
            item,
            {
                "findings": "evidence",
                "sources": ["https://example.com/evidence"],
                "conclusion": "port it or not",
                "reason": "strategy",
                "escalation": {
                    "kind": "strategy",
                    "question": "port or abandon?",
                    "options": ["port", "abandon"],
                },
            },
        )
        # The schema still refuses a strategy "boundary": no owner card is ever
        # opened for it. Three identical failures exhaust the bounded retry and
        # leave a technical tier-3 card that quotes the schema error verbatim.
        self.assertTrue(res.ok, res.error)
        gates_list = self.db.list_gates(item_id=item.id)
        self.assertEqual(len(gates_list), 1)
        from autofactory import gates as gate_helpers

        self.assertEqual(gate_helpers.classify_gate(gates_list[0]), "technical")
        self.assertEqual(gates_list[0].details["error_class"], "schema_error")
        self.assertIn("escalation 'kind' must be one of", gates_list[0].details["error"])
        # A technical escalation is not an owner decision: an unknown class
        # routes to the resolver instead of opening an owner card or parking.
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.BLOCKED)
        self.assertIs(gates_list[0].status, GateStatus.DEFERRED)
        from autofactory import gates as gate_helpers

        holder = gate_helpers.support_item_id(gates_list[0])
        self.assertTrue(holder)
        self.assertIsNotNone(self.db.get_item(holder))

    def test_deferred_support_retry_does_not_reset_the_cost_bound(self) -> None:
        cfg = _cfg(self.tmp)
        item = self._running(Stage.RESEARCHING)
        for idx in range(3):
            self._add_spend(item, Stage.RESEARCHING, idx + 1, 4.0)
        self.db.append_event(
            "item",
            item.id,
            "item.transitioned",
            actor="runtime",
            payload={
                "to_status": "queued",
                "reason": "deferred: support transient nonzero_exit retry 1 in 60s",
            },
        )
        omp = mock.Mock()
        res = run_support_stage(
            self.db,
            cfg,
            omp,
            item,
            repo_dir=Path(cfg.app.paths.repo_dir),
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )
        omp.run_stage.assert_not_called()
        self.assertTrue(res.ok)
        retired = self.db.get_item(item.id)
        self.assertEqual(retired.status, ItemStatus.RETIRED)
        self.assertEqual(retired.stage, Stage.RETIRED)
        self.assertEqual(
            retired.spec["support"]["verdict"],
            "technical_budget_exhausted:loop_bound",
        )
        self.assertEqual(
            retired.spec["support"]["budget_exhausted"]["code"],
            "technical_budget_exhausted:loop_bound",
        )

    def test_research_licence_escalation_opens_license_gate(self) -> None:
        cfg = _cfg(self.tmp)
        item = self._running(Stage.RESEARCHING)
        res = self._run(
            cfg,
            item,
            {
                "findings": "the checkpoint card is non-commercial",
                "sources": ["https://example.com/model-card"],
                "conclusion": "the license needs an operator ruling",
                "reason": "license is an operator decision",
                "escalation": {
                    "kind": "license",
                    "question": "accept the non-commercial terms?",
                    "options": ["accept", "reject"],
                },
            },
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)
        gates = self.db.list_gates(item_id=item.id)
        self.assertEqual([g.gate_type for g in gates], [GateType.LICENSE_UNLOCK])
        self.assertEqual(gates[0].details["decision_kind"], "license")

    def _authoring_run(self, *, requires=None, request_boot=True, **extra_payload):
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(
            self.tmp,
            sparkrun_bin=str(_write_fake_sparkrun(self.tmp / "sparkrun", {"issues": []})),
        )
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.AUTHORING, recipe_path="recipes/explore/example.yaml")
        payload = {
            "paths": ["recipes/explore/example.yaml"],
            "summary": "add the example arm",
            "request_boot": request_boot,
            "verification_recipe": "recipes/explore/example.yaml",
            "reason": "needs a boot proof",
            **extra_payload,
        }
        if requires is not None:
            payload["requires"] = requires
        res = self._run(
            cfg,
            item,
            payload,
            write_recipe=("recipes/explore/example.yaml", "model: org/example\n"),
        )
        return bare, src, cfg, item, res

    def test_authoring_truncates_an_over_long_summary_and_records_it(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(
            self.tmp,
            sparkrun_bin=str(_write_fake_sparkrun(self.tmp / "sparkrun", {"issues": []})),
        )
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.AUTHORING, recipe_path="recipes/explore/example.yaml")
        long_summary = "word " * 1000  # 5000 chars with no sentence boundary
        res = self._run(
            cfg,
            item,
            {
                "paths": ["recipes/explore/example.yaml"],
                "summary": long_summary,
                "request_boot": False,
                "verification_recipe": "recipes/explore/example.yaml",
                "reason": "needs no boot",
            },
            write_recipe=("recipes/explore/example.yaml", "model: org/example\n"),
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.VERIFYING, ItemStatus.QUEUED))
        summary = updated.spec["support"]["artifacts"]["summary"]
        self.assertLessEqual(len(summary), 2000)
        self.assertTrue(summary.endswith("…[truncated]"))
        event = self.db.list_recent_events(
            entity_type="item", entity_id=item.id, event_type="payload_truncated"
        )[-1]
        field = event.payload["fields"][0]
        self.assertEqual(field["field"], "summary")
        self.assertEqual(field["original_chars"], len(long_summary.strip()))
        self.assertEqual(field["kept_chars"], len(summary))
        self.assertEqual(field["limit"], 2000)
        run_events = self.db.list_recent_events(
            entity_type="stage_run", event_type="payload_truncated"
        )
        self.assertEqual(len(run_events), 1)
        self.assertEqual(run_events[0].payload["item_id"], item.id)

    def test_authoring_autofixes_the_mechanical_spelling_guard(self) -> None:
        brit = "licen" + "ce"
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(
            self.tmp,
            sparkrun_bin=str(_write_fake_sparkrun(self.tmp / "sparkrun", {"issues": []})),
        )
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.AUTHORING, recipe_path="recipes/explore/example.yaml")
        res = self._run(
            cfg,
            item,
            {
                "paths": ["recipes/explore/example.yaml"],
                "summary": "add the example arm",
                "request_boot": False,
                "verification_recipe": "recipes/explore/example.yaml",
                "reason": "needs no boot",
            },
            write_recipe=(
                "recipes/explore/example.yaml",
                f"model: org/example\n# {brit} terms\n",
            ),
        )
        self.assertTrue(res.ok, res.error)
        support = self.db.get_item(item.id).spec["support"]
        last = support["last_validation"]
        self.assertTrue(last["ok"])
        self.assertEqual(
            [
                (f["path"], f["line"], f["token"], f["replacement"])
                for f in last["autofix"]
            ],
            [("recipes/explore/example.yaml", 2, brit, "license")],
        )
        events = self.db.list_recent_events(
            entity_type="item", entity_id=item.id, event_type="guard_autofix"
        )
        self.assertTrue(events)
        self.assertEqual(events[-1].payload["files"], last["autofix"])
        committed = _git(
            bare, "show", f"autofactory/{item.id}:recipes/explore/example.yaml"
        )
        self.assertNotIn(brit, committed)
        self.assertIn("license", committed)

    def test_mixed_validation_failure_autofixes_then_briefs_exact_lines(self) -> None:
        brit = "licen" + "ce"
        bad_ip = ".".join(["10", "0", "0", "31"])
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(
            self.tmp,
            sparkrun_bin=str(_write_fake_sparkrun(self.tmp / "sparkrun", {"issues": []})),
        )
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.AUTHORING, recipe_path="recipes/explore/example.yaml")
        payload = {
            "paths": ["recipes/explore/example.yaml"],
            "summary": "add the example arm",
            "request_boot": False,
            "verification_recipe": "recipes/explore/example.yaml",
            "reason": "needs no boot",
        }
        contexts: list[str] = []

        def run_stage(stage: str, **kwargs: object) -> OmpRunResult:
            workspace = Path(str(kwargs["cwd"]))
            target = workspace / "recipes" / "explore" / "example.yaml"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                f"model: org/example\n# {brit} terms\n# host {bad_ip}\n",
                encoding="utf-8",
            )
            contexts.append(str(kwargs["context_block"]))
            return OmpRunResult(ok=True, stage=stage, returncode=0, payload=payload)

        omp = mock.Mock()
        omp.run_stage.side_effect = run_stage
        res = run_support_stage(
            self.db,
            cfg,
            omp,
            item,
            repo_dir=Path(cfg.app.paths.repo_dir),
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )
        self.assertEqual(omp.run_stage.call_count, 3)
        self.assertTrue(res.ok)  # a tier-3 card is opened
        gate = self.db.list_gates(item_id=item.id)[0]
        self.assertEqual(gate.details["error_class"], "validation_failed")
        brief = contexts[1]
        self.assertIn("tracked-rfc1918-ip", brief)
        self.assertIn("recipes/explore/example.yaml:3", brief)
        self.assertIn(bad_ip, brief)
        run = self.db.list_stage_runs(item_id=item.id)[-1]
        first = run.output["attempts"][0]
        self.assertIn("findings", first)
        self.assertIn(bad_ip, first["findings"][0]["text"])
        autofixes = self.db.list_recent_events(
            entity_type="item", entity_id=item.id, event_type="guard_autofix"
        )
        self.assertEqual(autofixes[-1].payload["files"][0]["token"], brit)

    def test_authoring_accepts_a_declared_deletion_of_a_tracked_recipe(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        recipe = src / "recipes" / "qwen4" / "old.yaml"
        recipe.write_text("model: org/example\n", encoding="utf-8")
        _git(src, "add", ".")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Add old arm")
        _git(src, "push", "origin", "main")
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.AUTHORING)
        payload = {
            "paths": ["recipes/qwen4/old.yaml", "attic/qwen4/old.yaml"],
            "summary": "Retire the qwen4 old arm to the attic",
            "request_boot": False,
            "reason": "operator retirement batch",
            "requires": [],
        }

        def run_stage(stage: str, **kwargs: object) -> OmpRunResult:
            workspace = Path(str(kwargs["cwd"]))
            target = workspace / "attic" / "qwen4"
            target.mkdir(parents=True, exist_ok=True)
            source = workspace / "recipes" / "qwen4" / "old.yaml"
            if source.exists():
                source.rename(target / "old.yaml")
            return OmpRunResult(ok=True, stage=stage, returncode=0, payload=payload)

        omp = mock.Mock()
        omp.run_stage.side_effect = run_stage
        res = run_support_stage(
            self.db,
            cfg,
            omp,
            item,
            repo_dir=Path(cfg.app.paths.repo_dir),
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.VERIFYING, ItemStatus.QUEUED))
        changed = set(updated.spec["support"]["artifacts"]["changed_files"])
        self.assertEqual(changed, {"recipes/qwen4/old.yaml", "attic/qwen4/old.yaml"})
        branch = f"autofactory/{item.id}"
        listing = _git(bare, "ls-tree", "-r", "--name-only", branch).splitlines()
        self.assertIn("attic/qwen4/old.yaml", listing)
        self.assertNotIn("recipes/qwen4/old.yaml", listing)
        self.assertEqual(
            _git(bare, "show", f"{branch}:attic/qwen4/old.yaml"),
            "model: org/example",
        )

    def test_authoring_refuses_a_declared_deletion_that_is_not_tracked(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.AUTHORING)
        res = self._run(
            cfg,
            item,
            {
                "paths": ["recipes/qwen4/ghost.yaml"],
                "summary": "Remove a file that is not tracked",
                "request_boot": False,
                "reason": "negative control",
                "requires": [],
            },
        )
        self.assertEqual(self.db.get_item(item.id).stage, Stage.AUTHORING)
        run = self.db.list_stage_runs(item_id=item.id)[-1]
        self.assertEqual(run.status, "failed")
        self.assertIn(
            "declared path does not exist", str(run.output["attempts"])
        )
        self.assertTrue(self.db.list_gates(item_id=item.id))

    def test_authoring_commits_and_records_boot_request(self) -> None:
        bare, src, cfg, item, res = self._authoring_run()
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.VERIFYING, ItemStatus.QUEUED))
        self.assertIn("artifacts", updated.spec["support"])
        self.assertIn("verification_boot", updated.spec["support"])
        self.assertIn(f"autofactory/{item.id}", _git(bare, "branch", "--list"))

    def test_updates_decline_authoring_leaves_the_recipe_unchanged(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        recipe = src / "recipes" / "explore" / "example.yaml"
        recipe.parent.mkdir(parents=True, exist_ok=True)
        recipe.write_text(
            "model: LiquidAI/LFM3-1.7B-GGUF:Q4_K_M\n"
            "model_revision: cd0c74c575b5c416f3011b5b4c298077f26ca8c2\n",
            encoding="utf-8",
        )
        _git(src, "add", ".")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Add recipe")
        _git(src, "push", "origin", "main")
        cfg = _cfg(
            self.tmp,
            sparkrun_bin=str(_write_fake_sparkrun(self.tmp / "sparkrun", {"issues": []})),
        )
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.AUTHORING,
            recipe_path="recipes/explore/example.yaml",
            model_repo="openmodelkit/LFM3-1.7B-Omarchy-LoRA-Q4_K_M-llamacpp-OMK",
            spec={
                "source": "updates",
                "updates": {
                    "evidence": [
                        {
                            "pinned": "LiquidAI/LFM3-1.7B-GGUF",
                            "observed": "openmodelkit/LFM3-1.7B-Omarchy-LoRA-Q4_K_M-llamacpp-OMK",
                        }
                    ]
                },
                "support": {
                    "verification_boot": {
                        "recipe_path": "recipes/explore/example.yaml",
                        "node_cost": 1,
                    },
                    "verification_boot_progress": {"leg_receipts": {"default": "rcpt-old"}},
                },
            },
        )
        res = self._run(
            cfg,
            item,
            {
                "paths": ["tools/recipe-updates-accepted.json"],
                "summary": "record the declined quant finding",
                "request_boot": False,
                "reason": "accepted suppression; the recipe stays pinned",
            },
            write_recipe=(
                "tools/recipe-updates-accepted.json",
                '{"accepted": [], "lint_baseline": {}}\n',
            ),
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        support = updated.spec["support"]
        self.assertEqual(
            support["artifacts"]["changed_files"],
            ["tools/recipe-updates-accepted.json"],
        )
        self.assertNotIn("verification_boot", support)
        self.assertNotIn("verification_boot_progress", support)
        self.assertIn(
            "model: LiquidAI/LFM3-1.7B-GGUF:Q4_K_M",
            _git(bare, "show", f"autofactory/{item.id}:recipes/explore/example.yaml"),
        )

    def test_updates_authoring_may_restore_the_pinned_base_recipe(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        recipe = src / "recipes" / "explore" / "example.yaml"
        recipe.parent.mkdir(parents=True, exist_ok=True)
        recipe.write_text(
            "model: LiquidAI/LFM3-1.7B-GGUF:Q4_K_M\n"
            "model_revision: cd0c74c575b5c416f3011b5b4c298077f26ca8c2\n",
            encoding="utf-8",
        )
        _git(src, "add", ".")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Add recipe")
        _git(src, "push", "origin", "main")
        cfg = _cfg(
            self.tmp,
            sparkrun_bin=str(_write_fake_sparkrun(self.tmp / "sparkrun", {"issues": []})),
        )
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.AUTHORING,
            recipe_path="recipes/explore/example.yaml",
            model_repo="openmodelkit/LFM3-1.7B-Omarchy-LoRA-Q4_K_M-llamacpp-OMK",
            spec={
                "source": "updates",
                "updates": {
                    "evidence": [
                        {
                            "pinned": "LiquidAI/LFM3-1.7B-GGUF",
                            "observed": "openmodelkit/LFM3-1.7B-Omarchy-LoRA-Q4_K_M-llamacpp-OMK",
                        }
                    ]
                },
            },
        )
        res = self._run(
            cfg,
            item,
            {
                "paths": ["recipes/explore/example.yaml"],
                "summary": "restore the pinned base recipe",
                "request_boot": False,
                "reason": "the finding is declined",
            },
            write_recipe=(
                "recipes/explore/example.yaml",
                "model: LiquidAI/LFM3-1.7B-GGUF:Q4_K_M\n"
                "model_revision: cd0c74c575b5c416f3011b5b4c298077f26ca8c2\n"
                "# restored base pin\n",
            ),
        )
        self.assertTrue(res.ok, res.error)
        self.assertTrue(self.db.get_item(item.id).spec["support"]["last_validation"]["ok"])

    def test_updates_authoring_still_rejects_an_unrelated_model(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        recipe = src / "recipes" / "explore" / "example.yaml"
        recipe.parent.mkdir(parents=True, exist_ok=True)
        recipe.write_text(
            "model: LiquidAI/LFM3-1.7B-GGUF:Q4_K_M\n"
            "model_revision: cd0c74c575b5c416f3011b5b4c298077f26ca8c2\n",
            encoding="utf-8",
        )
        _git(src, "add", ".")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Add recipe")
        _git(src, "push", "origin", "main")
        cfg = _cfg(
            self.tmp,
            sparkrun_bin=str(_write_fake_sparkrun(self.tmp / "sparkrun", {"issues": []})),
        )
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.AUTHORING,
            recipe_path="recipes/explore/example.yaml",
            model_repo="openmodelkit/LFM3-1.7B-Omarchy-LoRA-Q4_K_M-llamacpp-OMK",
            spec={
                "source": "updates",
                "updates": {
                    "evidence": [
                        {
                            "pinned": "LiquidAI/LFM3-1.7B-GGUF",
                            "observed": "openmodelkit/LFM3-1.7B-Omarchy-LoRA-Q4_K_M-llamacpp-OMK",
                        }
                    ]
                },
            },
        )
        res = self._run(
            cfg,
            item,
            {
                "paths": ["recipes/explore/example.yaml"],
                "summary": "write an unrelated model",
                "request_boot": False,
                "reason": "wrong model",
            },
            write_recipe=(
                "recipes/explore/example.yaml",
                "model: org/unrelated\n",
            ),
        )
        runs = self.db.list_stage_runs(item_id=item.id)
        self.assertTrue(
            any("model-mismatch" in json.dumps(run.output) for run in runs),
            [run.output for run in runs],
        )
        self.assertNotEqual(self.db.get_item(item.id).stage, Stage.VERIFYING)

    def test_authoring_with_no_repository_change_records_a_receipt_not_a_branch(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.AUTHORING)
        res = self._run(
            cfg,
            item,
            {
                "paths": ["README.md"],
                "summary": "confirm the docs already match",
                "request_boot": False,
                "requires": [],
                "reason": "the doc is already current",
            },
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.VERIFYING, ItemStatus.QUEUED))
        support = updated.spec["support"]
        receipt_id = support["artifacts"]["receipt_id"]
        self.assertEqual(support["artifacts"]["changed_files"], [])
        self.assertFalse(support["artifacts"]["commit_sha"])
        self.assertEqual(support["no_pr_reason"], f"no repository change; receipt {receipt_id}")
        self.assertFalse(updated.pr_branch)
        self.assertFalse(updated.pr_url)
        self.assertNotIn(f"autofactory/{item.id}", _git(bare, "branch", "--list"))
        receipt = self.db.get_receipt(receipt_id)
        assert receipt is not None
        self.assertEqual(receipt.boot_verdict, "no_repository_change")

    def test_authoring_noop_merge_repair_with_verify_advances_to_verifying(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.AUTHORING,
            spec={
                "merge_fix": {
                    "pr_number": 645,
                    "head_branch": "autofactory/item-8c6fb8693a56",
                    "head_sha": "a" * 40,
                }
            },
        )
        prior = IsolatedWorkspace(
            source_repo=src,
            workspaces_root=cfg.app.paths.workspaces_dir,
            item_id=item.id,
            run_id="prior",
            sparkrun_bin=cfg.app.sparkrun.binary,
            gh_bin=cfg.app.github.gh_binary,
        )
        prior.clone()
        spec = dict(item.spec)
        spec["support"] = {"workspace_path": str(prior.path)}
        item = self.db.update_item(
            item.id, expected_version=item.version, spec=spec, actor="test"
        )
        res = self._run(
            cfg,
            item,
            {
                "paths": [],
                "summary": "the PR branch already carries the pushed repair",
                "request_boot": False,
                "reason": "the live head is repaired; no further edit was needed",
                "requires": [
                    {"kind": "verify", "summary": "re-check PR #645 checks and mergeability"}
                ],
                "members": [],
                "cost_usd": 0.0,
                "duration_h": 0.0,
            },
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.VERIFYING, ItemStatus.QUEUED))
        support = updated.spec["support"]
        self.assertEqual(support["artifacts"]["paths"], [])
        self.assertEqual(support["artifacts"]["changed_files"], [])
        self.assertEqual(support["artifacts"]["commit_sha"], "")
        self.assertTrue(support["artifacts"]["receipt_id"])
        self.assertNotIn(f"autofactory/{item.id}", _git(bare, "branch", "--list"))
        events = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=item.id)
            if event.event_type == "support.retry_required"
        ]
        self.assertEqual(events, [])

    def test_runtime_item_validates_the_arm_on_its_own_shape(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(
            self.tmp,
            sparkrun_bin=str(_write_fake_sparkrun(self.tmp / "sparkrun", {"issues": []})),
        )
        cfg.app.paths.repo_dir = src
        item = self.db.create_item(
            kind=ItemKind.RUNTIME,
            title="Runtime pin",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            model_repo="sgl-project/sglang",
            node_cost=1,
        )
        item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        res = self._run(
            cfg,
            item,
            {
                "paths": ["recipes/explore/example.yaml"],
                "summary": "runtime arm on the engine pin",
                "request_boot": True,
                "verification_recipe": "recipes/explore/example.yaml",
                "reason": "the arm boots on two nodes",
            },
            write_recipe=(
                "recipes/explore/example.yaml",
                "model: org/checkpoint\n"
                "min_nodes: 2\n"
                "runtime: sglang\n"
                "defaults:\n"
                "  tensor_parallel: 2\n",
            ),
        )
        self.assertTrue(res.ok, res.error)
        support = self.db.get_item(item.id).spec["support"]
        self.assertEqual(support["verification_boot"]["node_cost"], 2)
        self.assertTrue(support["last_validation"]["ok"])

    def test_model_support_card_validates_the_live_recipe_on_its_own_shape(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        recipe = src / "recipes" / "explore" / "example.yaml"
        recipe.parent.mkdir(parents=True, exist_ok=True)
        recipe.write_text(
            "model: org/example\n"
            "min_nodes: 4\n"
            "defaults:\n"
            "  tensor_parallel: 4\n",
            encoding="utf-8",
        )
        _git(src, "add", ".")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Add TP4 recipe")
        _git(src, "push", "origin", "main")
        cfg = _cfg(
            self.tmp,
            sparkrun_bin=str(_write_host_check_sparkrun(self.tmp / "sparkrun", min_hosts=4)),
        )
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.AUTHORING,
            recipe_path="recipes/explore/example.yaml",
            node_cost=1,
        )
        res = self._run(
            cfg,
            item,
            {
                "paths": ["README.md"],
                "summary": "decline the update; keep the live TP4 recipe",
                "request_boot": True,
                "verification_recipe": "recipes/explore/example.yaml",
                "reason": "the recipe stays on four nodes",
            },
            write_recipe=("README.md", "# Registry\n\nupdated\n"),
        )
        self.assertTrue(res.ok, res.error)
        support = self.db.get_item(item.id).spec["support"]
        self.assertTrue(support["last_validation"]["ok"], support["last_validation"])
        self.assertEqual(support["verification_boot"]["node_cost"], 4)

    def test_model_support_card_boots_the_live_recipe_on_its_own_shape(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        recipe = src / "recipes" / "explore" / "example.yaml"
        recipe.parent.mkdir(parents=True, exist_ok=True)
        recipe.write_text(
            "model: org/example\n"
            "min_nodes: 4\n"
            "defaults:\n"
            "  tensor_parallel: 4\n",
            encoding="utf-8",
        )
        _git(src, "add", ".")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Add TP4 recipe")
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            recipe_path="recipes/explore/example.yaml",
            node_cost=1,
            spec={
                "support": {
                    "verification_boot": {
                        "recipe_path": "recipes/explore/example.yaml",
                        "node_cost": 4,
                    }
                }
            },
        )
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        executor = _RecordingBootExecutor()
        res = self._run(
            cfg,
            item,
            {
                "verdict": "pass",
                "checks": [{"name": "boot", "result": "pass", "evidence": "healthy 42s"}],
                "reason": "the four-node boot is healthy",
            },
            lease_manager=LeaseManager(self.db, make_test_fleet_config()),
            executor=executor,
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(len(executor.seen_nodes), 1)
        self.assertEqual(len(executor.seen_nodes[0]), 4)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertEqual(self.db.get_item(item.id).stage, Stage.DONE)

    def test_authoring_one_file_change_creates_exactly_one_branch(self) -> None:
        bare, src, cfg, item, res = self._authoring_run()
        self.assertTrue(res.ok, res.error)
        support = self.db.get_item(item.id).spec["support"]
        self.assertEqual(support["artifacts"]["changed_files"], ["recipes/explore/example.yaml"])
        branches = [
            line
            for line in _git(bare, "branch", "--list", f"autofactory/{item.id}").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(branches), 1)
        self.assertNotIn("receipt_id", support["artifacts"])

    def test_authoring_records_the_opened_pr(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(
            self.tmp,
            sparkrun_bin=str(_write_fake_sparkrun(self.tmp / "sparkrun", {"issues": []})),
        )
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.AUTHORING, recipe_path="recipes/explore/example.yaml")
        url = "https://github.com/example/repo/pull/9"
        with mock.patch(
            "autofactory.workspace.IsolatedWorkspace.open_or_update_pr",
            return_value=PublishedPR(
                branch="autofactory/x",
                commit_sha="0" * 40,
                pr_url=url,
                created=True,
                title="support",
            ),
        ):
            res = self._run(
                cfg,
                item,
                {
                    "paths": ["recipes/explore/example.yaml"],
                    "summary": "add the example arm",
                    "request_boot": False,
                    "verification_recipe": "recipes/explore/example.yaml",
                    "reason": "needs a PR",
                },
                write_recipe=("recipes/explore/example.yaml", "model: org/example\n"),
            )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual(updated.pr_url, url)
        self.assertEqual(updated.spec["support"]["artifacts"]["pr_url"], url)
        self.assertNotIn("pr_error", updated.spec["support"])

    def test_authoring_records_a_gh_pr_failure(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(
            self.tmp,
            sparkrun_bin=str(_write_fake_sparkrun(self.tmp / "sparkrun", {"issues": []})),
        )
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.AUTHORING, recipe_path="recipes/explore/example.yaml")
        with mock.patch(
            "autofactory.workspace.IsolatedWorkspace.open_or_update_pr",
            side_effect=WorkspaceError("gh pr create failed (rc=1): no GitHub remote"),
        ):
            res = self._run(
                cfg,
                item,
                {
                    "paths": ["recipes/explore/example.yaml"],
                    "summary": "add the example arm",
                    "request_boot": False,
                    "verification_recipe": "recipes/explore/example.yaml",
                    "reason": "needs a PR",
                },
                write_recipe=("recipes/explore/example.yaml", "model: org/example\n"),
            )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        support = updated.spec["support"]
        self.assertIn("no GitHub remote", support["pr_error"]["error"])
        self.assertFalse(updated.pr_url)
        self.assertTrue(updated.pr_branch)
        self.assertTrue(support["artifacts"]["commit_sha"])

    def test_authoring_retry_binds_the_existing_workspace(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(
            self.tmp,
            sparkrun_bin=str(_write_fake_sparkrun(self.tmp / "sparkrun", {"issues": []})),
        )
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.AUTHORING, recipe_path="recipes/explore/example.yaml")
        prior = IsolatedWorkspace(
            source_repo=src,
            workspaces_root=cfg.app.paths.workspaces_dir,
            item_id=item.id,
            run_id="prior",
            sparkrun_bin=cfg.app.sparkrun.binary,
            gh_bin=cfg.app.github.gh_binary,
        )
        prior.clone()
        correction = prior.path / "recipes" / "explore" / "example.yaml"
        correction.parent.mkdir(parents=True)
        correction.write_text("model: org/example\n", encoding="utf-8")
        self.db.update_item(
            item.id,
            expected_version=item.version,
            spec={"support": {"workspace_path": str(prior.path)}},
            actor="test",
        )
        item = self.db.get_item(item.id)
        res = self._run(
            cfg,
            item,
            {
                "paths": ["recipes/explore/example.yaml"],
                "summary": "add the example arm",
                "request_boot": False,
                "verification_recipe": "recipes/explore/example.yaml",
                "reason": "retry after a verifying fail",
            },
            write_recipe=("recipes/explore/example.yaml", "model: org/example\n"),
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.VERIFYING, ItemStatus.QUEUED))
        self.assertEqual(updated.spec["support"]["workspace_path"], str(prior.path))
        self.assertEqual(len(updated.spec["support"]["artifacts"]["commit_sha"]), 40)
        self.assertIn(f"autofactory/{item.id}", _git(bare, "branch", "--list"))

    def test_authoring_build_need_creates_consumer_bound_asset_card(self) -> None:
        bare, src, cfg, item, res = self._authoring_run(
            requires=[
                {
                    "kind": "build",
                    "package": "demo-image",
                    "dockerfile": "recipes/explore/Dockerfile.demo",
                    "tag": "v1",
                    "recipe_path": "recipes/explore/example.yaml",
                    "summary": "build the fork image",
                }
            ],
            request_boot=False,
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.VERIFYING, ItemStatus.QUEUED))
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertNotIn("asset_acquisitions", updated.spec.get("support") or {})
        acquired = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=item.id)
            if event.event_type == "asset.acquired"
        ]
        self.assertEqual(acquired, [])
        cards = [
            asset
            for asset in self.db.list_items(kind=ItemKind.ASSET)
            if asset.stage not in (Stage.DONE, Stage.RETIRED)
        ]
        self.assertEqual(len(cards), 1)
        asset = cards[0]
        self.assertEqual(asset.spec["asset"]["kind"], "build")
        self.assertEqual(asset.spec["asset"]["consumer_item_id"], item.id)
        self.assertIn(item.id, self.db.get_blocked(asset.id))
        self.assertEqual(self.db.get_blockers(item.id), [asset.id])
        # The verifying stage waits on the dependency instead of dispatching.
        handler = mock.Mock()
        sched = FactoryScheduler(
            self.db,
            support_handlers={Stage.VERIFYING: handler},
            support_dispatch=True,
            support_max_runs=1,
            dispatch_slots_fn=lambda: 4,
        )
        tick = sched.tick(max_dispatches=4)
        self.assertEqual(tick.support_dispatched, ())
        self.assertIn(f"blocked_by:{asset.id}", tick.skipped_reasons.get(item.id, ""))
        handler.assert_not_called()

    def test_authoring_requires_create_asset_cards_not_spend(self) -> None:
        """Download/build requirements become asset cards, never a consumer gate."""
        revision = "a" * 40
        bare, src, cfg, item, res = self._authoring_run(
            requires=[
                {
                    "kind": "download",
                    "model_repo": "Org/Model",
                    "model_revision": revision,
                    "summary": "hf download Org/Model",
                },
                {
                    "kind": "build",
                    "package": "demo-image",
                    "dockerfile": "recipes/explore/Dockerfile.demo",
                    "tag": "v1",
                    "recipe_path": "recipes/explore/example.yaml",
                    "summary": "build and push ghcr.io/org/demo-image:v1",
                },
            ],
            request_boot=False,
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        cards = [
            asset
            for asset in self.db.list_items(kind=ItemKind.ASSET)
            if asset.stage not in (Stage.DONE, Stage.RETIRED)
        ]
        self.assertEqual(len(cards), 2)
        self.assertEqual(
            sorted(card.spec["asset"]["kind"] for card in cards),
            ["build", "download"],
        )
        download = next(c for c in cards if c.spec["asset"]["kind"] == "download")
        self.assertEqual(
            download.spec["asset"]["key"], f"download:Org/Model@{revision}"
        )
        self.assertTrue(download.model_repo == "Org/Model")
        self.assertEqual(download.model_revision, revision)
        self.assertEqual(
            sorted(self.db.get_blockers(item.id)), sorted(card.id for card in cards)
        )
        events = [
            event
            for event in self.db.list_events(entity_id=item.id)
            if event.event_type == "asset.acquisition_required"
        ]
        self.assertEqual(len(events), 2)

    def test_authoring_download_identity_must_resolve(self) -> None:
        root = Path(self.tmp) / "identity-ws"
        (root / "recipes").mkdir(parents=True)
        (root / "recipes" / "arm.yaml").write_text(
            "model: org/example\n", encoding="utf-8"
        )
        item = self.db.create_item(kind=ItemKind.MODEL, title="No pin")
        with self.assertRaises(SupportStageError):
            support_mod._support_download_identity_for_authoring(
                item,
                root,
                "recipes/arm.yaml",
                {"verification_recipe": "recipes/arm.yaml"},
                {"kind": "download", "summary": "pull it"},
            )
        self.assertFalse(
            support_mod._executable_build({"kind": "build", "summary": "build it"})
        )

    def test_authoring_retry_need_requeues_in_budget(self) -> None:
        bare, src, cfg, item, res = self._authoring_run(
            requires=[{"kind": "retry", "summary": "retry the failed boot on node-35"}],
            request_boot=False,
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.AUTHORING, ItemStatus.QUEUED))
        events = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=item.id)
            if event.event_type == "support.retry_required"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["decision_kind"], "retry")
        self.assertEqual(
            [req["kind"] for req in events[0].payload["requirements"]], ["retry"]
        )

    def test_escalation_unpriced_spend_stays_owner_held(self) -> None:
        cfg = _cfg(self.tmp)
        item = self._running(Stage.RESEARCHING)
        res = self._run(
            cfg,
            item,
            {
                "findings": "a second node would shorten the wall clock",
                "sources": ["https://example.com/evidence"],
                "conclusion": "the extra capacity is a money commitment",
                "escalation": {
                    "kind": "spend",
                    "question": "rent a second GB10 for three hours?",
                    "options": ["approve"],
                    "requirements": [
                        {"kind": "spend", "summary": "rent a second GB10 for 3 h"}
                    ],
                },
                "reason": "the extra capacity is not otherwise avoidable",
            },
        )
        self.assertTrue(res.ok, res.error)
        gate = self.db.list_gates(item_id=item.id)[0]
        self.assertEqual(gate.gate_type, GateType.FAILURE_TRIAGE)
        self.assertEqual(gate.details["decision_kind"], "spend")
        self.assertEqual(gate.details["boundary"], "spend")
        report = resolve_owner_gates(self.db, {"failure_triage": True})
        self.assertEqual(report["resolved"], [])
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)

    def test_download_requirement_with_daemon_prose_is_not_deploy(self) -> None:
        """Concrete asset/failure/money kinds are never relabelled as deploy."""
        download = {
            "kind": "download",
            "summary": "hf download org/model on the daemon head",
        }
        self.assertFalse(support_mod._is_deploy_requirement(download))
        self.assertFalse(
            support_mod._is_deploy_escalation(
                {
                    "kind": "spend",
                    "question": "The daemon head still lacks the checkpoint; download?",
                    "requirements": [download],
                }
            )
        )
        self.assertTrue(
            support_mod._is_deploy_escalation(
                {"kind": "deploy", "question": "restart autofactory", "requirements": []}
            )
        )

    def test_delegated_verifying_deploy_plus_retry_keeps_deploy_kind_and_waits(self) -> None:
        """A validated deploy escalation beside a retry waits; it is not retired."""
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        source = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Blocked asset source",
            track=Track.PRODUCTION,
            stage=Stage.ASSET_ACQUISITION,
        )
        source_gate = self.db.open_gate(
            source.id,
            GateType.FAILURE_TRIAGE,
            "asset acquisition failed",
            details={"support_class": "technical"},
            pause_item=False,
            initial_status=GateStatus.DEFERRED,
        )
        item = self._running(
            Stage.VERIFYING,
            spec={
                "delegation": {
                    "source_gate_id": source_gate.id,
                    "source_item_id": source.id,
                    "tier": 2,
                }
            },
        )
        res = self._run(
            cfg,
            item,
            {
                "verdict": "inconclusive",
                "checks": [
                    {
                        "name": "live_probe",
                        "result": "fail",
                        "evidence": "the running daemon still has the old probe",
                    }
                ],
                "reason": "the corrected probe is not live in the daemon yet",
                "escalation": {
                    "kind": "deploy",
                    "question": "Deploy the corrected probe and retry the blocked acquisition",
                    "options": ["Merge the support branch, restart the daemon, and retry"],
                    "requirements": [
                        {
                            "kind": "deploy",
                            "summary": "merge the support branch and restart autofactory.service",
                        },
                        {
                            "kind": "retry",
                            "summary": "retry the blocked asset acquisition",
                        },
                    ],
                },
            },
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.VERIFYING, ItemStatus.QUEUED))
        deploy = updated.spec["support"]["deploy_required"]
        self.assertEqual(
            [req["kind"] for req in deploy["requirements"]], ["deploy", "retry"]
        )
        self.assertIs(self.db.get_gate(source_gate.id).status, GateStatus.DEFERRED)

        # The next daemon start wakes the wait; a passing live verification then
        # approves the source gate and requeues the blocked acquisition.
        self.db.update_item(
            item.id,
            expected_version=updated.version,
            next_retry_at=time.time() + 86400,
            actor="test",
        )
        self.assertIn(
            item.id, clear_deploy_prerequisites(self.db, deployed_head="head-after-deploy")
        )
        landed = self.db.get_item(item.id)
        resumed = self.db.transition_item(
            item.id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
            expected_version=landed.version,
        )
        res = self._run(
            cfg,
            resumed,
            {
                "verdict": "pass",
                "checks": [
                    {
                        "name": "live_probe",
                        "result": "pass",
                        "evidence": "the live probe now recognizes the Infernix layout",
                    }
                ],
                "reason": "the corrected probe is live",
                "gate_outcome": {
                    "decision": "approve",
                    "rationale": "the blocked acquisition can retry with the fixed probe",
                },
            },
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(
            (self.db.get_item(item.id).stage, self.db.get_item(item.id).status),
            (Stage.DONE, ItemStatus.DONE),
        )
        self.assertIs(self.db.get_gate(source_gate.id).status, GateStatus.APPROVED)
        source_now = self.db.get_item(source.id)
        self.assertEqual(
            (source_now.stage, source_now.status),
            (Stage.ASSET_ACQUISITION, ItemStatus.QUEUED),
        )

    def test_deploy_requirement_waits_for_the_daemon_without_an_owner_card(self) -> None:
        """A deploy prerequisite is recorded and waited on, never a second card or retirement."""
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(
            self.tmp,
            sparkrun_bin=str(_write_fake_sparkrun(self.tmp / "sparkrun", {"issues": []})),
        )
        cfg.app.paths.repo_dir = src
        source = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Source gate owner",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
        )
        source_gate = self.db.open_gate(
            source.id,
            GateType.FAILURE_TRIAGE,
            "technical escalation",
            details={"support_class": "technical"},
            pause_item=False,
            initial_status=GateStatus.DEFERRED,
        )
        item = self._running(
            Stage.AUTHORING,
            recipe_path="recipes/explore/example.yaml",
            node_cost=4,
            tp=4,
            spec={
                "delegation": {
                    "source_gate_id": source_gate.id,
                    "source_item_id": source.id,
                    "tier": 2,
                }
            },
        )
        res = self._run(
            cfg,
            item,
            {
                "paths": ["recipes/explore/example.yaml"],
                "summary": "measure per-rank memory growth",
                "request_boot": True,
                "verification_recipe": "recipes/explore/example.yaml",
                "reason": "the option C measurement path",
                "requires": [
                    {
                        "kind": "deploy",
                        "summary": "merge the support branch into the daemon checkout "
                        "and restart autofactory.service",
                    }
                ],
            },
            write_recipe=("recipes/explore/example.yaml", "model: org/example\n"),
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.VERIFYING, ItemStatus.QUEUED))
        self.assertIn("deploy_required", updated.spec["support"])
        self.assertNotEqual(updated.stage, Stage.RETIRED)
        gates_on_item = self.db.list_gates(item_id=item.id)
        self.assertEqual(gates_on_item, [])
        still_deferred = self.db.get_gate(source_gate.id)
        self.assertIs(still_deferred.status, GateStatus.DEFERRED)
        self.assertNotIn("boundary", still_deferred.details)

        handler = mock.Mock()
        sched = FactoryScheduler(
            self.db,
            support_handlers={Stage.VERIFYING: handler},
            support_dispatch=True,
            support_max_runs=1,
            dispatch_slots_fn=lambda: 4,
        )
        report = sched.tick(max_dispatches=4)
        self.assertEqual(report.support_dispatched, ())
        self.assertEqual(report.skipped_reasons.get(item.id), "deploy_pending")

        held = self.db.get_item(item.id)
        self.db.update_item(
            item.id,
            expected_version=held.version,
            next_retry_at=time.time() + 86400,
            actor="test",
        )
        self.assertIn(
            item.id, clear_deploy_prerequisites(self.db, deployed_head="head-after-deploy")
        )
        landed = self.db.get_item(item.id)
        self.assertTrue(landed.spec["support"]["deploy_required"]["landed_at"])
        self.assertEqual(landed.spec["support"]["deploy_required"]["deploy_head"], "head-after-deploy")
        self.assertEqual(landed.next_retry_at, 0.0)
        cleared_events = [
            event
            for event in self.db.list_events(entity_id=item.id)
            if event.event_type == "item.deploy_wait_cleared"
        ]
        self.assertEqual(len(cleared_events), 1)
        self.assertEqual(cleared_events[0].payload["outcome"], "queued")
        self.assertTrue(cleared_events[0].payload["free"])
        # A startup under the head the wait now records does nothing.
        self.assertEqual(
            clear_deploy_prerequisites(self.db, deployed_head="head-after-deploy"), []
        )
        self.assertEqual(
            len(
                [
                    event
                    for event in self.db.list_events(entity_id=item.id)
                    if event.event_type == "item.deploy_wait_cleared"
                ]
            ),
            1,
        )
        report = sched.tick(max_dispatches=4)
        self.assertEqual(report.support_dispatched, (item.id,))

    def _deploy_wait_item(self, head: str, *, status: ItemStatus = ItemStatus.QUEUED) -> Item:
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title="waits on the daemon build",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
            status=status,
            spec={
                "support": {
                    "deploy_required": {
                        "summary": "merge the support branch and restart autofactory.service",
                        "requirements": [],
                        "stage": "verifying",
                        "requested_at": "2026-12-01T00:00:00.000000Z",
                        "deploy_head": head,
                    }
                }
            },
        )

    def _deploy_events(self, item_id: str) -> list:
        return [
            event
            for event in self.db.list_events(entity_id=item_id)
            if event.event_type == "item.deploy_wait_cleared"
        ]

    def test_changed_build_head_clears_the_deploy_wait_once_and_free(self) -> None:
        item = self._deploy_wait_item("head-a", status=ItemStatus.BLOCKED)
        # An unknown identity cannot prove a different build is running.
        self.assertEqual(clear_deploy_prerequisites(self.db, deployed_head=""), [])
        self.assertEqual(self._deploy_events(item.id), [])
        cleared = clear_deploy_prerequisites(self.db, deployed_head="head-b")
        self.assertEqual(cleared, [item.id])
        live = self.db.get_item(item.id)
        self.assertEqual(live.status, ItemStatus.QUEUED)
        self.assertEqual(live.next_retry_at, 0.0)
        deploy = live.spec["support"]["deploy_required"]
        self.assertEqual(deploy["deploy_head"], "head-b")
        self.assertTrue(deploy["landed_at"])
        events = self._deploy_events(item.id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["outcome"], "queued")
        self.assertTrue(events[0].payload["free"])
        self.assertFalse(events[0].payload["counted_as_attempt"])
        self.assertEqual(self.db.list_stage_runs(item_id=item.id), [])
        self.assertEqual(clear_deploy_prerequisites(self.db, deployed_head="head-b"), [])
        self.assertEqual(len(self._deploy_events(item.id)), 1)

    def test_deploy_wait_on_an_expired_reservation_requeues_free(self) -> None:
        item = self._deploy_wait_item("head-a")
        card = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "Reserve four nodes",
            details={
                "support_class": "owner",
                "boundary": "hardware",
                "reservation": {"node_cost": 4, "tp": 4, "pp": 1, "duration_h": 1.0},
                "reservation_hold": {"expires_at": time.time() - 60.0},
            },
            pause_item=False,
        )
        self.db.resolve_gate(card.id, GateStatus.APPROVED, actor="operator")
        cleared = clear_deploy_prerequisites(self.db, deployed_head="head-b")
        self.assertEqual(cleared, [item.id])
        live = self.db.get_item(item.id)
        # An expired reservation window no longer opens a renewal card.
        self.assertEqual((live.stage, live.status), (Stage.VERIFYING, ItemStatus.QUEUED))
        pending = [
            gate
            for gate in self.db.list_gates(item_id=item.id)
            if gate.status is GateStatus.PENDING
        ]
        self.assertEqual(pending, [])
        events = self._deploy_events(item.id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["outcome"], "queued")
        self.assertFalse(events[0].payload["counted_as_attempt"])

    def _waiting_gate(self, item_id: str, *, holder: str = "") -> Gate:
        details = {
            "support_class": "technical",
            "stage": "verifying",
            "agent_handling": {
                "state": "waiting",
                "tier": 2,
                "started_at": "2026-12-07T03:13:41.529394Z",
                "waiting_reason": "",
            },
            "agent_updates": [{"text": "waiting for the daemon deploy", "at": "2026-12-07T03:44:02Z"}],
        }
        if holder:
            details["agent_handling"]["support_item_id"] = holder
        return self.db.open_gate(
            item_id,
            GateType.FAILURE_TRIAGE,
            "verifying failed",
            details=details,
            pause_item=False,
            initial_status=GateStatus.DEFERRED,
        )

    def test_cleared_wait_corrects_the_handling_record_and_its_badge(self) -> None:
        from autofactory.webdjango import cards

        item = self._deploy_wait_item("head-a", status=ItemStatus.BLOCKED)
        gate = self._waiting_gate(item.id)
        cleared = clear_deploy_prerequisites(self.db, deployed_head="head-b")
        self.assertEqual(cleared, [item.id])
        handling = self.db.get_gate(gate.id).details["agent_handling"]
        self.assertEqual(handling["state"], "queued")
        self.assertEqual(handling["waiting_reason"], "")
        self.assertEqual(handling["support_item_id"], "")
        events = self._deploy_events(item.id)
        correction = events[0].payload["handling_corrections"][0]
        self.assertEqual(correction["gate_id"], gate.id)
        self.assertEqual(correction["old"]["state"], "waiting")
        self.assertEqual(correction["old"]["waiting_reason"], "")
        self.assertFalse(correction["holder_kept"])
        # The board badge now follows the item's real state, not the dead wait.
        badge = cards.delegated_badge(
            {"id": gate.id, "status": "deferred", "gate_type": "failure_triage"},
            handling,
            {"status": "queued", "stage": "verifying", "updated_at": "2026-12-07T04:00:00Z"},
        )
        self.assertEqual(badge, ("Queued · held by the support cap", "warn"))
        # A second run corrects nothing and adds no event.
        self.assertEqual(clear_deploy_prerequisites(self.db, deployed_head="head-b"), [])
        self.assertEqual(self.db.get_gate(gate.id).details["agent_handling"], handling)
        corrected = [
            event
            for event in self.db.list_events(entity_id=item.id)
            if event.event_type == "item.deploy_wait_state_corrected"
        ]
        self.assertEqual(corrected, [])

    def test_landed_wait_corrects_stale_handling_on_a_rerun(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="landed deploy wait",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
            status=ItemStatus.BLOCKED,
            spec={
                "support": {
                    "deploy_required": {
                        "summary": "restart autofactory.service",
                        "stage": "verifying",
                        "requested_at": "2026-12-07T03:44:02.879215Z",
                        "landed_at": "2026-12-07T03:44:32.293464Z",
                        "landed_by": "startup-deploy",
                        "deploy_head": "head-b",
                    }
                }
            },
        )
        gate = self._waiting_gate(item.id)
        cleared = clear_deploy_prerequisites(self.db, deployed_head="head-b")
        self.assertEqual(cleared, [])
        handling = self.db.get_gate(gate.id).details["agent_handling"]
        self.assertEqual(handling["state"], "blocked")
        self.assertEqual(handling["waiting_reason"], "")
        events = [
            event
            for event in self.db.list_events(entity_id=item.id)
            if event.event_type == "item.deploy_wait_state_corrected"
        ]
        self.assertEqual(len(events), 1)
        correction = events[0].payload["corrections"][0]
        self.assertEqual(correction["old"]["state"], "waiting")
        self.assertFalse(events[0].payload["counted_as_attempt"])
        self.assertEqual(clear_deploy_prerequisites(self.db, deployed_head="head-b"), [])
        self.assertEqual(
            len(
                [
                    event
                    for event in self.db.list_events(entity_id=item.id)
                    if event.event_type == "item.deploy_wait_state_corrected"
                ]
            ),
            1,
        )

    def test_corrected_handling_keeps_only_a_live_holder(self) -> None:
        holder = self.db.create_item(
            kind=ItemKind.MODEL,
            title="finished holder",
            track=Track.SUPPORT,
            stage=Stage.DONE,
            status=ItemStatus.DONE,
        )
        item = self._deploy_wait_item("head-a", status=ItemStatus.BLOCKED)
        gate = self._waiting_gate(item.id, holder=holder.id)
        self.assertIn(item.id, clear_deploy_prerequisites(self.db, deployed_head="head-b"))
        handling = self.db.get_gate(gate.id).details["agent_handling"]
        self.assertEqual(handling["state"], "queued")
        self.assertEqual(handling["support_item_id"], "")
        correction = self._deploy_events(item.id)[0].payload["handling_corrections"][0]
        self.assertEqual(correction["old"]["support_item_id"], holder.id)
        self.assertFalse(correction["holder_kept"])

    def test_authoring_asset_requirements_create_cards_without_false_acquired(self) -> None:
        revision = "b" * 40
        bare, src, cfg, item, res = self._authoring_run(
            requires=[
                {
                    "kind": "build",
                    "package": "demo-image",
                    "dockerfile": "recipes/explore/Dockerfile.demo",
                    "tag": "v1",
                    "recipe_path": "recipes/explore/example.yaml",
                    "summary": "build the fork image",
                },
                {
                    "kind": "download",
                    "model_repo": "Org/Model",
                    "model_revision": revision,
                    "summary": "pull the 41 GiB checkpoint",
                },
            ],
            request_boot=False,
            cost_usd=0.0,
            duration_h=1.5,
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        acquired = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=item.id)
            if event.event_type == "asset.acquired"
        ]
        self.assertEqual(acquired, [])
        updated = self.db.get_item(item.id)
        self.assertNotIn("asset_acquisitions", updated.spec.get("support") or {})
        cards = [
            asset
            for asset in self.db.list_items(kind=ItemKind.ASSET)
            if asset.stage not in (Stage.DONE, Stage.RETIRED)
        ]
        self.assertEqual(len(cards), 2)
        self.assertEqual(
            sorted(self.db.get_blockers(item.id)), sorted(card.id for card in cards)
        )

    def test_operational_escalation_records_a_deploy_wait_not_an_owner_question(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.RESEARCHING)
        operational = (
            "Merge the support branch into the daemon checkout and restart "
            "autofactory.service so the new watchdog code is live."
        )
        res = self._run(
            cfg,
            item,
            {
                "findings": "the fix is committed in the support workspace",
                "sources": [],
                "conclusion": "the daemon needs the new code",
                "reason": "a restart is required to observe the fix",
                "escalation": {"kind": "deploy", "question": operational},
            },
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual(
            (updated.stage, updated.status), (Stage.RESEARCHING, ItemStatus.QUEUED)
        )
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertIn("deploy_required", updated.spec["support"])

    def test_long_owner_question_is_one_sentence_with_the_rationale_in_why(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.RESEARCHING)
        rationale = (
            "The checkpoint is 41 GiB, sits behind a gated repository, and the "
            "operator's standing rule is that every multi-gigabyte pull is asked "
            "before it starts because the shared pool is nearly full. "
        ) * 3
        res = self._run(
            cfg,
            item,
            {
                "findings": "the arm needs one gated checkpoint",
                "sources": [],
                "conclusion": "a spend decision is required",
                "reason": "the pull needs owner approval",
                "escalation": {"kind": "spend", "question": rationale},
            },
        )
        self.assertTrue(res.ok, res.error)
        gates = self.db.list_gates(item_id=item.id)
        self.assertEqual(len(gates), 1)
        details = gates[0].details
        self.assertLessEqual(len(details["question"]), 160)
        self.assertNotIn("41 GiB", details["question"])
        self.assertIn("41 GiB", details["why"])
        self.assertEqual(details["items"], [])
        self.assertTrue(details["on_decline"])

    def test_second_owner_need_merges_into_the_open_card(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.RESEARCHING)
        open_card = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "Owner (spend) for a quartet",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "question": "Approve the checkpoint spend?",
            },
            pause_item=False,
        )
        res = self._run(
            cfg,
            item,
            {
                "findings": "the arm needs a second checkpoint",
                "sources": [],
                "conclusion": "a spend decision is required",
                "reason": "the checkpoint spend is not avoidable",
                "escalation": {
                    "kind": "spend",
                    "question": "Approve the checkpoint spend?",
                    "options": ["approve"],
                    "requirements": [
                        {"kind": "spend", "summary": "pull the 41 GiB checkpoint"}
                    ],
                },
            },
        )
        self.assertTrue(res.ok, res.error)
        gates = self.db.list_gates(item_id=item.id)
        self.assertEqual([g.id for g in gates], [open_card.id])
        merged = gates[0].details["merged_needs"]
        self.assertEqual(len(merged), 1)
        self.assertIn("pull the 41 GiB checkpoint", json.dumps(merged[0]))
        self.assertIn("pull the 41 GiB checkpoint", gates[0].details["question"])
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)

    def test_verifying_pass_marks_done(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.VERIFYING)
        res = self._run(
            cfg,
            item,
            {
                "verdict": "pass",
                "checks": [{"name": "pin", "result": "pass", "evidence": "engine=v1"}],
                "reason": "the pin matches the receipt",
            },
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.DONE, ItemStatus.DONE))
        self.assertTrue(updated.shipped_at)
        self.assertEqual(updated.spec["support"]["verification"]["verdict"], "pass")
        self.assertEqual(
            updated.spec["support"]["no_pr_reason"],
            "measurement-only: no repository change was published",
        )

    def test_repair_verifying_without_a_new_head_is_refused(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            spec={"merge_fix": {"pr_number": 37, "head_sha": "a" * 40}},
        )
        view = {
            "state": "OPEN",
            "url": "https://github.com/littlecedar/sparkrun-recipe-registry/pull/37",
            "headRefOid": "a" * 40,
            "statusCheckRollup": [
                {"name": "gate", "status": "COMPLETED", "conclusion": "SUCCESS"}
            ],
        }
        with mock.patch(
            "autofactory.pipeline.support.probe_pr_state", return_value=view
        ), mock.patch(
            "autofactory.pipeline.support.repair_supersession", return_value=None
        ):
            res = self._run(
                cfg,
                item,
                {
                    "verdict": "pass",
                    "checks": [{"name": "gate", "result": "pass", "evidence": "green"}],
                    "reason": "the gate is green",
                },
            )
        self.assertIsNotNone(res.gate)
        self.assertEqual(res.error_class, "repair_ineffective")
        self.assertIn('"new_head": "' + "a" * 40 + '"', res.detail)
        updated = self.db.get_item(item.id)
        self.assertNotEqual(updated.stage, Stage.DONE)
        self.assertNotEqual(updated.status, ItemStatus.DONE)

    def test_repair_verifying_with_a_green_new_head_completes(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            spec={"merge_fix": {"pr_number": 38, "head_sha": "a" * 40}},
        )
        view = {
            "state": "OPEN",
            "url": "https://github.com/littlecedar/sparkrun-recipe-registry/pull/38",
            "headRefOid": "b" * 40,
            "statusCheckRollup": [
                {"name": "gate", "status": "COMPLETED", "conclusion": "SUCCESS"}
            ],
        }
        with mock.patch(
            "autofactory.pipeline.support.probe_pr_state", return_value=view
        ), mock.patch(
            "autofactory.pipeline.support.repair_supersession", return_value=None
        ):
            res = self._run(
                cfg,
                item,
                {
                    "verdict": "pass",
                    "checks": [{"name": "gate", "result": "pass", "evidence": "green"}],
                    "reason": "the gate is green on the pushed head",
                },
            )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.DONE, ItemStatus.DONE))

    def test_repair_verifying_input_carries_the_pr_state(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        view = {
            "state": "OPEN",
            "url": "https://github.com/littlecedar/sparkrun-recipe-registry/pull/39",
            "headRefOid": "b" * 40,
            "statusCheckRollup": [
                {"name": "gate", "status": "COMPLETED", "conclusion": "SUCCESS"}
            ],
        }
        contexts: list[dict] = []

        def _captured(payload: dict, item, probe):
            omp = OmpRunner(omp_bin=str(_make_scripted_omp(self.tmp / "omp39", payload)))
            original = omp.run_stage

            def capture(stage: str, **kwargs: object):
                contexts.append(json.loads(str(kwargs["context_block"])))
                return original(stage, **kwargs)

            omp.run_stage = capture
            with mock.patch(
                "autofactory.pipeline.support.probe_pr_state", return_value=probe
            ), mock.patch(
                "autofactory.pipeline.support.repair_supersession", return_value=None
            ):
                return run_support_stage(
                    self.db,
                    cfg,
                    omp,
                    item,
                    repo_dir=Path(cfg.app.paths.repo_dir),
                    receipts_root=self.tmp / "state" / "receipts",
                    transcript_dir=self.tmp / "state" / "sessions" / "support",
                )

        payload = {
            "verdict": "pass",
            "checks": [{"name": "gate", "result": "pass", "evidence": "green"}],
            "reason": "the gate is green on the pushed head",
        }
        item = self._running(
            Stage.VERIFYING,
            spec={"merge_fix": {"pr_number": 39, "head_sha": "a" * 40}},
        )
        res = _captured(payload, item, view)
        self.assertTrue(res.ok, res.error)
        self.assertEqual(
            contexts[0]["pr"],
            {
                "state": "OPEN",
                "head_sha": "b" * 40,
                "merged": False,
                "check_verdict": "green",
            },
        )
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.DONE, ItemStatus.DONE))

        # Mutation control: removing the `pr` field fails the guard closed, so
        # the turn never marks the repair done.
        contexts.clear()
        item = self._running(
            Stage.VERIFYING,
            spec={"merge_fix": {"pr_number": 40, "head_sha": "a" * 40}},
        )
        res = _captured(payload, item, None)
        self.assertNotIn("pr", contexts[0])
        self.assertEqual(res.error_class, "repair_ineffective")
        updated = self.db.get_item(item.id)
        self.assertNotEqual((updated.stage, updated.status), (Stage.DONE, ItemStatus.DONE))

    def test_repair_verifying_retry_refreshes_the_pr_state(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            spec={"merge_fix": {"pr_number": 41, "head_sha": "a" * 40}},
        )
        pending = {
            "state": "OPEN",
            "url": "https://github.com/littlecedar/sparkrun-recipe-registry/pull/41",
            "headRefOid": "b" * 40,
            "statusCheckRollup": [{"name": "gate", "status": "IN_PROGRESS"}],
        }
        green = {
            **pending,
            "statusCheckRollup": [
                {"name": "gate", "status": "COMPLETED", "conclusion": "SUCCESS"}
            ],
        }
        contexts: list[dict] = []
        payloads = iter(
            [
                {
                    "verdict": "inconclusive",
                    "checks": [{"name": "gate", "result": "pending", "evidence": "running"}],
                    "reason": "the gate is still running",
                },
                {
                    "verdict": "pass",
                    "checks": [{"name": "gate", "result": "pass", "evidence": "green"}],
                    "reason": "the gate is green on the pushed head",
                },
            ]
        )

        def run_stage(stage: str, **kwargs: object) -> OmpRunResult:
            contexts.append(json.loads(str(kwargs["context_block"])))
            return OmpRunResult(ok=True, stage=stage, returncode=0, payload=next(payloads))

        omp = OmpRunner(omp_bin="/bin/true")
        with mock.patch.object(OmpRunner, "run_stage", side_effect=run_stage), mock.patch(
            "autofactory.pipeline.support.probe_pr_state",
            side_effect=[pending, green, green],
        ) as probe, mock.patch(
            "autofactory.pipeline.support.repair_supersession", return_value=None
        ):
            res = run_support_stage(
                self.db,
                cfg,
                omp,
                item,
                repo_dir=Path(cfg.app.paths.repo_dir),
                receipts_root=self.tmp / "state" / "receipts",
                transcript_dir=self.tmp / "state" / "sessions" / "support",
            )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(probe.call_count, 3)
        self.assertEqual(contexts[0]["pr"]["check_verdict"], "pending")
        self.assertEqual(contexts[1]["pr"]["check_verdict"], "green")
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.DONE, ItemStatus.DONE))

    def test_repair_verifying_pending_checks_defers_instead_of_gating(self) -> None:
        _, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            spec={"merge_fix": {"pr_number": 43, "head_sha": "a" * 40}},
        )
        pending = {
            "state": "OPEN",
            "headRefOid": "b" * 40,
            "statusCheckRollup": [{"name": "gate", "status": "IN_PROGRESS"}],
        }
        payload = {
            "verdict": "inconclusive",
            "checks": [{"name": "gate", "result": "pending", "evidence": "running"}],
            "reason": "the gate is still running",
        }
        omp = OmpRunner(omp_bin="/bin/true")
        with mock.patch.object(
            OmpRunner,
            "run_stage",
            return_value=OmpRunResult(ok=True, stage="verifying", returncode=0, payload=payload),
        ) as run, mock.patch(
            "autofactory.pipeline.support.probe_pr_state",
            side_effect=[pending, pending],
        ) as probe, mock.patch(
            "autofactory.pipeline.support.repair_supersession", return_value=None
        ):
            res = run_support_stage(
                self.db,
                cfg,
                omp,
                item,
                repo_dir=Path(cfg.app.paths.repo_dir),
                receipts_root=self.tmp / "state" / "receipts",
                transcript_dir=self.tmp / "state" / "sessions" / "support",
            )
        self.assertTrue(res.ok, res.error)
        self.assertTrue(res.deferred)
        self.assertEqual(res.exec_status, "deferred")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(probe.call_count, 2)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.VERIFYING, ItemStatus.QUEUED))
        self.assertGreater(updated.next_retry_at, time.time())
        self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def test_repair_verifying_pending_pass_and_fail_defer(self) -> None:
        _, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        omp = OmpRunner(omp_bin="/bin/true")
        cases = [
            (
                44,
                "pass",
                {"checks": [{"name": "gate", "result": "pass", "evidence": "green"}]},
            ),
            (
                45,
                "fail",
                {
                    "checks": [{"name": "gate", "result": "fail", "evidence": "running"}],
                    "next_stage": "authoring",
                },
            ),
        ]
        for number, verdict, extra in cases:
            with self.subTest(verdict=verdict):
                item = self._running(
                    Stage.VERIFYING,
                    spec={"merge_fix": {"pr_number": number, "head_sha": "a" * 40}},
                )
                pending = {
                    "state": "OPEN",
                    "headRefOid": "b" * 40,
                    "statusCheckRollup": [{"name": "gate", "status": "IN_PROGRESS"}],
                }
                payload = {"verdict": verdict, "reason": "checks are pending", **extra}
                with mock.patch.object(
                    OmpRunner,
                    "run_stage",
                    return_value=OmpRunResult(
                        ok=True, stage="verifying", returncode=0, payload=payload
                    ),
                ) as run, mock.patch(
                    "autofactory.pipeline.support.probe_pr_state",
                    side_effect=[pending, pending],
                ) as probe, mock.patch(
                    "autofactory.pipeline.support.repair_supersession", return_value=None
                ):
                    res = run_support_stage(
                        self.db,
                        cfg,
                        omp,
                        item,
                        repo_dir=Path(cfg.app.paths.repo_dir),
                        receipts_root=self.tmp / "state" / "receipts",
                        transcript_dir=self.tmp / "state" / "sessions" / "support",
                    )
                self.assertTrue(res.ok, res.error)
                self.assertTrue(res.deferred)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(probe.call_count, 2)
                updated = self.db.get_item(item.id)
                self.assertEqual(
                    (updated.stage, updated.status), (Stage.VERIFYING, ItemStatus.QUEUED)
                )
                self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def test_repair_verifying_real_failure_still_retries_while_checks_pending(self) -> None:
        _, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            spec={"merge_fix": {"pr_number": 46, "head_sha": "a" * 40}},
        )
        pending = {
            "state": "OPEN",
            "headRefOid": "b" * 40,
            "statusCheckRollup": [{"name": "gate", "status": "IN_PROGRESS"}],
        }
        omp = OmpRunner(omp_bin="/bin/true")
        failed = OmpRunResult(
            ok=False,
            stage="verifying",
            returncode=1,
            error_class="runner_error",
            error_detail="the runner failed before producing a payload",
        )
        with mock.patch.object(
            OmpRunner, "run_stage", return_value=failed
        ) as run, mock.patch(
            "autofactory.pipeline.support.probe_pr_state",
            side_effect=[pending, pending, pending],
        ), mock.patch(
            "autofactory.pipeline.support.repair_supersession", return_value=None
        ):
            res = run_support_stage(
                self.db,
                cfg,
                omp,
                item,
                repo_dir=Path(cfg.app.paths.repo_dir),
                receipts_root=self.tmp / "state" / "receipts",
                transcript_dir=self.tmp / "state" / "sessions" / "support",
            )
        self.assertFalse(res.deferred)
        self.assertEqual(run.call_count, 3)

    def test_repair_verifying_pass_reprobes_as_checks_finish(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            spec={"merge_fix": {"pr_number": 42, "head_sha": "a" * 40}},
        )
        pending = {
            "state": "OPEN",
            "url": "https://github.com/littlecedar/sparkrun-recipe-registry/pull/42",
            "headRefOid": "b" * 40,
            "statusCheckRollup": [{"name": "gate", "status": "IN_PROGRESS"}],
        }
        green = {
            **pending,
            "statusCheckRollup": [
                {"name": "gate", "status": "COMPLETED", "conclusion": "SUCCESS"}
            ],
        }
        contexts: list[dict] = []
        payload = {
            "verdict": "pass",
            "checks": [{"name": "gate", "result": "pass", "evidence": "green"}],
            "reason": "the gate finished green during the turn",
        }

        def run_stage(stage: str, **kwargs: object) -> OmpRunResult:
            contexts.append(json.loads(str(kwargs["context_block"])))
            return OmpRunResult(ok=True, stage=stage, returncode=0, payload=payload)

        omp = OmpRunner(omp_bin="/bin/true")
        with mock.patch.object(OmpRunner, "run_stage", side_effect=run_stage), mock.patch(
            "autofactory.pipeline.support.probe_pr_state",
            side_effect=[pending, green],
        ) as probe, mock.patch(
            "autofactory.pipeline.support.repair_supersession", return_value=None
        ):
            res = run_support_stage(
                self.db,
                cfg,
                omp,
                item,
                repo_dir=Path(cfg.app.paths.repo_dir),
                receipts_root=self.tmp / "state" / "receipts",
                transcript_dir=self.tmp / "state" / "sessions" / "support",
            )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(contexts[0]["pr"]["check_verdict"], "pending")
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.DONE, ItemStatus.DONE))

    def test_repair_verifying_defers_while_checks_are_pending(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            spec={"merge_fix": {"pr_number": 43, "head_sha": "a" * 40}},
        )
        pending = {
            "state": "OPEN",
            "url": "https://github.com/littlecedar/sparkrun-recipe-registry/pull/43",
            "headRefOid": "b" * 40,
            "statusCheckRollup": [{"name": "gate", "status": "IN_PROGRESS"}],
        }
        payload = {
            "verdict": "inconclusive",
            "checks": [{"name": "gate", "result": "pending", "evidence": "running"}],
            "reason": "the gate is still running",
        }
        omp = OmpRunner(omp_bin="/bin/true")
        with mock.patch.object(
            OmpRunner,
            "run_stage",
            return_value=OmpRunResult(
                ok=True, stage="verifying", returncode=0, payload=payload
            ),
        ) as run_stage, mock.patch(
            "autofactory.pipeline.support.probe_pr_state", return_value=pending
        ), mock.patch(
            "autofactory.pipeline.support.repair_supersession", return_value=None
        ):
            res = run_support_stage(
                self.db,
                cfg,
                omp,
                item,
                repo_dir=Path(cfg.app.paths.repo_dir),
                receipts_root=self.tmp / "state" / "receipts",
                transcript_dir=self.tmp / "state" / "sessions" / "support",
            )
        self.assertEqual(run_stage.call_count, 1)
        self.assertTrue(res.ok, res.error)
        self.assertTrue(res.deferred)
        self.assertEqual(res.exec_status, "deferred")
        self.assertIn("pending", res.detail)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.VERIFYING, ItemStatus.QUEUED))
        self.assertGreater(updated.next_retry_at, time.time())
        runs = self.db.list_stage_runs(item_id=item.id)
        self.assertEqual(runs[-1].status, "deferred")
        self.assertEqual(runs[-1].error_class, "repair_checks_pending")
        self.assertEqual(
            [
                event.event_type
                for event in self.db.list_recent_events(
                    entity_type="item", entity_id=item.id
                )
                if event.event_type == "resolver.escalated"
            ],
            [],
        )

    def test_repair_verifying_red_checks_do_not_defer(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            spec={"merge_fix": {"pr_number": 44, "head_sha": "a" * 40}},
        )
        red = {
            "state": "OPEN",
            "url": "https://github.com/littlecedar/sparkrun-recipe-registry/pull/44",
            "headRefOid": "b" * 40,
            "statusCheckRollup": [
                {"name": "gate", "status": "COMPLETED", "conclusion": "FAILURE"}
            ],
        }
        payload = {
            "verdict": "inconclusive",
            "checks": [{"name": "gate", "result": "red", "evidence": "failed"}],
            "reason": "the gate failed",
        }
        omp = OmpRunner(omp_bin="/bin/true")
        with mock.patch.object(
            OmpRunner,
            "run_stage",
            return_value=OmpRunResult(
                ok=True, stage="verifying", returncode=0, payload=payload
            ),
        ), mock.patch(
            "autofactory.pipeline.support.probe_pr_state", return_value=red
        ), mock.patch(
            "autofactory.pipeline.support.repair_supersession", return_value=None
        ):
            res = run_support_stage(
                self.db,
                cfg,
                omp,
                item,
                repo_dir=Path(cfg.app.paths.repo_dir),
                receipts_root=self.tmp / "state" / "receipts",
                transcript_dir=self.tmp / "state" / "sessions" / "support",
            )
        self.assertFalse(res.deferred)
        self.assertIsNotNone(res.gate)
        self.assertEqual(len(self.db.list_gates(item_id=item.id)), 1)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.BLOCKED)

    def test_closed_repair_pr_retires_without_a_verifying_turn(self) -> None:
        cfg = _cfg(self.tmp)
        item = self._running(
            Stage.VERIFYING,
            spec={"merge_fix": {"pr_number": 62, "head_sha": "a" * 40}},
        )
        evidence = {
            "pr_number": 62,
            "state": "CLOSED",
            "head_sha": "a" * 40,
            "superseded_by_pr": "72",
            "merged_pr_numbers": [72],
        }
        with mock.patch(
            "autofactory.pipeline.support.probe_pr_state", return_value=None
        ), mock.patch(
            "autofactory.pipeline.support.repair_supersession", return_value=evidence
        ), mock.patch(
            "autofactory.pipeline.support.repair_effectiveness",
            side_effect=AssertionError("effective probe on a non-open PR"),
        ), mock.patch.object(
            OmpRunner, "run_stage", side_effect=AssertionError("a turn was spent")
        ):
            res = self._run(
                cfg,
                item,
                {
                    "verdict": "pass",
                    "checks": [{"name": "gate", "result": "pass", "evidence": "green"}],
                    "reason": "the gate is green",
                },
            )
        self.assertTrue(res.ok)
        self.assertEqual(res.exec_status, "superseded")
        self.assertIsNone(res.gate)
        updated = self.db.get_item(item.id)
        self.assertEqual(
            (updated.stage, updated.status), (Stage.RETIRED, ItemStatus.RETIRED)
        )
        self.assertEqual(updated.spec["superseded_by_pr"], "72")
        self.assertEqual(updated.spec["merge_fix"]["superseded_by_pr"], "72")
        self.assertEqual(self.db.list_stage_runs(item_id=item.id), [])
        superseded = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=item.id)
            if event.event_type == "item.repair_superseded"
        ]
        self.assertEqual(len(superseded), 1)
        self.assertEqual(superseded[0].payload["superseded_by_pr"], "72")

    def test_mutation_control_without_the_supersession_guard_the_closed_pr_turn_fails(
        self,
    ) -> None:
        """Neutralising the PR-state guard reproduces the incident's spent turn."""
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            spec={"merge_fix": {"pr_number": 62, "head_sha": "a" * 40}},
        )
        closed = {
            "pr_number": 62,
            "old_head": "a" * 40,
            "new_head": "a" * 40,
            "state": "CLOSED",
            "check_verdict": "green",
        }
        with mock.patch(
            "autofactory.pipeline.support.repair_supersession", return_value=None
        ), mock.patch(
            "autofactory.pipeline.support.repair_effectiveness",
            return_value=(False, "repair_pr_not_open", closed),
        ):
            res = self._run(
                cfg,
                item,
                {
                    "verdict": "pass",
                    "checks": [{"name": "gate", "result": "pass", "evidence": "green"}],
                    "reason": "the gate is green",
                },
            )
        self.assertIsNotNone(res.gate)
        self.assertEqual(res.error_class, "repair_ineffective")
        updated = self.db.get_item(item.id)
        self.assertNotEqual(updated.stage, Stage.RETIRED)
        self.assertEqual(len(self.db.list_stage_runs(item_id=item.id)), 1)
        self.assertFalse(
            [
                event
                for event in self.db.list_events(entity_type="item", entity_id=item.id)
                if event.event_type == "item.repair_superseded"
            ]
        )

    def test_mutation_control_without_the_effectiveness_guard_an_unmoved_head_completes(
        self,
    ) -> None:
        """Neutralising the head check lets an unchanged head reach done."""
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            spec={"merge_fix": {"pr_number": 37, "head_sha": "a" * 40}},
        )
        evidence = {
            "pr_number": 37,
            "old_head": "a" * 40,
            "new_head": "a" * 40,
            "state": "OPEN",
            "check_verdict": "green",
        }
        with mock.patch(
            "autofactory.pipeline.support.repair_supersession", return_value=None
        ), mock.patch(
            "autofactory.pipeline.support.repair_effectiveness",
            return_value=(True, "repair_effective", evidence),
        ):
            res = self._run(
                cfg,
                item,
                {
                    "verdict": "pass",
                    "checks": [{"name": "gate", "result": "pass", "evidence": "green"}],
                    "reason": "the gate is green",
                },
            )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.DONE, ItemStatus.DONE))

    def test_verifying_fail_returns_to_authoring(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.VERIFYING)
        res = self._run(
            cfg,
            item,
            {
                "verdict": "fail",
                "checks": [{"name": "pin", "result": "fail", "evidence": "engine=v2"}],
                "next_stage": "authoring",
                "reason": "the pin moved under the recipe",
            },
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.AUTHORING, ItemStatus.QUEUED))

    def test_verifying_input_carries_the_support_history_and_api_url(self) -> None:
        """The stage input itself carries the bounded digest of every prior turn."""
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        cfg.app.server = SimpleNamespace(host="0.0.0.0", port=9100)
        item = self._running(Stage.VERIFYING)
        for n in range(1, 6):
            run = self.db.create_stage_run(
                item_id=item.id,
                stage=Stage.VERIFYING,
                attempt=n,
                runner_kind=RunnerKind.OMP,
            )
            self.db.finish_stage_run(
                run.id,
                status="failed",
                error_detail="e" * 2000 if n == 5 else f"boom {n}",
                output={"payload": {"verdict": "fail", "checks": [{"name": "pin"}]}},
            )
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE stage_runs SET started_at = ? WHERE id = ?",
                    (f"2026-12-01T00:00:{n:02d}Z", run.id),
                )
        capture = self.tmp / "captured-prompt.txt"
        omp = OmpRunner(
            omp_bin=str(
                _make_scripted_omp(
                    self.tmp / "omp-capture",
                    {
                        "verdict": "fail",
                        "checks": [{"name": "pin", "result": "fail", "evidence": "x"}],
                        "next_stage": "authoring",
                        "reason": "the pin moved",
                    },
                    capture_prompt=capture,
                )
            )
        )
        res = run_support_stage(
            self.db,
            cfg,
            omp,
            item,
            repo_dir=Path(cfg.app.paths.repo_dir),
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )
        self.assertTrue(res.ok, res.error)
        prompt = capture.read_text(encoding="utf-8")
        self.assertIn("## Stage Input", prompt)
        self.assertIn("http://127.0.0.1:9100", prompt)
        self.assertNotIn("{factory.api_url}", prompt)
        context = json.loads(prompt.split("## Stage Input", 1)[1].strip())
        block = context["support_history"]
        self.assertFalse(block["first_turn"])
        self.assertEqual(block["total"], 5)
        self.assertEqual(len(block["runs"]), 5)
        self.assertTrue(block["truncated"])  # the 2 000-char failure line was clipped
        self.assertEqual(block["runs"][0]["attempt"], 5)
        self.assertIn("verifying #1", block["runs"][-1]["line"])
        self.assertIn(block["runs"][-1]["run_id"], block["runs"][-1]["line"])
        self.assertEqual(block["runs"][0]["stage"], "verifying")
        self.assertEqual(block["runs"][0]["failure_line"], "e" * 297 + "...")
        self.assertEqual(block["runs"][0]["action"], "fail")
        self.assertEqual(block["runs"][0]["outcome"], "failed checks=1")
        self.assertIn("transcript", block["runs"][0])
        for entry in block["runs"]:
            self.assertLessEqual(len(json.dumps(entry)), 1600)
        self.assertLessEqual(len(json.dumps(block)), 20000)
        self.assertEqual(context["episode"], {"runs": 5, "spent_usd": 0.0, "max_usd": 10.0})
        self.assertEqual(context["factory"]["api_url"], "http://127.0.0.1:9100")
        # The finished run records which turns its prompt carried.
        finished = self.db.list_stage_runs(item_id=item.id)[-1]
        self.assertEqual(
            finished.output["context_runs"], [run["run_id"] for run in block["runs"]]
        )
        self.assertEqual(
            self.db.get_item(item.id).spec["support"]["last_context_runs"],
            [run["run_id"] for run in block["runs"]],
        )

    def _apply_direct(self, apply, item, payload):
        if apply is _apply_verifying:
            return apply(self.db, item, payload, None, actor="test")
        return apply(self.db, item, payload, actor="test")

    def test_illegal_agent_next_stage_is_refused_before_transition(self) -> None:
        cases = (
            (
                "backlog",
                _apply_backlog,
                Stage.BACKLOG,
                "done",
                {"plan": "p", "acceptance": ["a"], "reason": "r", "action": "dispatch"},
            ),
            (
                "research",
                _apply_research,
                Stage.RESEARCHING,
                "done",
                {"findings": "f", "sources": [], "conclusion": "c", "reason": "r"},
            ),
            (
                "verifying",
                _apply_verifying,
                Stage.VERIFYING,
                "backlog",
                {"verdict": "fail", "checks": [], "reason": "r"},
            ),
        )
        for name, apply, stage, illegal, base in cases:
            with self.subTest(handler=name):
                item = self._running(stage)
                with self.assertRaisesRegex(SupportStageError, "support track; allowed:"):
                    self._apply_direct(apply, item, {**base, "next_stage": illegal})
                unchanged = self.db.get_item(item.id)
                self.assertEqual((unchanged.stage, unchanged.status), (stage, ItemStatus.RUNNING))

    def test_legal_agent_next_stage_still_transitions(self) -> None:
        cases = (
            (
                "backlog",
                _apply_backlog,
                Stage.BACKLOG,
                "researching",
                Stage.RESEARCHING,
                {"plan": "p", "acceptance": ["a"], "reason": "r", "action": "dispatch"},
            ),
            (
                "research",
                _apply_research,
                Stage.RESEARCHING,
                "authoring",
                Stage.AUTHORING,
                {"findings": "f", "sources": [], "conclusion": "c", "reason": "r"},
            ),
            (
                "verifying",
                _apply_verifying,
                Stage.VERIFYING,
                "authoring",
                Stage.AUTHORING,
                {"verdict": "fail", "checks": [], "reason": "r"},
            ),
        )
        for name, apply, stage, proposed, target, base in cases:
            with self.subTest(handler=name):
                item = self._running(stage)
                res = self._apply_direct(apply, item, {**base, "next_stage": proposed})
                self.assertTrue(res.ok, res.error)
                updated = self.db.get_item(item.id)
                self.assertEqual((updated.stage, updated.status), (target, ItemStatus.QUEUED))

    def test_verifying_without_boot_request_never_leases(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(Stage.VERIFYING)
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.side_effect = AssertionError("leased without a boot request")
        res = self._run(
            cfg,
            item,
            {
                "verdict": "pass",
                "checks": [{"name": "pin", "result": "pass", "evidence": "engine=v1"}],
                "reason": "static evidence is enough",
            },
            lease_manager=lease_manager,
        )
        self.assertTrue(res.ok, res.error)
        lease_manager.acquire_for_shape.assert_not_called()

    def test_requested_boot_acquires_releases_and_records_unmeasured_receipt(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        recipe = src / "recipes" / "explore" / "example.yaml"
        recipe.parent.mkdir(parents=True, exist_ok=True)
        recipe.write_text("model: org/example\n", encoding="utf-8")
        _git(src, "add", ".")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Add recipe")
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            recipe_path="recipes/explore/example.yaml",
            spec={
                "support": {
                    "verification_boot": {
                        "recipe_path": "recipes/explore/example.yaml",
                        "node_cost": 1,
                    }
                }
            },
        )
        lease = SimpleNamespace(id="lease-support", node_ids=("node-31",))
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = lease

        class _StubExecutor:
            def execute(self, req):
                return ExecutionResult(
                    run_id=req.run_id,
                    status="healthy",
                    task_id="task-support",
                    teardown_clean=True,
                    oom_verdict="clean",
                    watchdog=SimpleNamespace(verdict="healthy", elapsed_s=42.0),
                    harvested_files=(),
                )

        res = self._run(
            cfg,
            item,
            {
                "verdict": "pass",
                "checks": [{"name": "boot", "result": "pass", "evidence": "healthy 42s"}],
                "reason": "the requested boot is healthy",
            },
            lease_manager=lease_manager,
            executor=_StubExecutor(),
        )
        self.assertTrue(res.ok, res.error)
        lease_manager.acquire_for_shape.assert_called_once()
        lease_manager.release.assert_called_once()
        receipts = self.db.list_receipts(item_id=item.id)
        self.assertEqual(len(receipts), 1)
        self.assertFalse(receipts[0].measured)
        self.assertEqual(receipts[0].boot_verdict, "healthy")
        self.assertEqual(self.db.get_item(item.id).stage, Stage.DONE)
        runs = self.db.list_stage_runs(item_id=item.id)
        self.assertEqual({r.runner_kind for r in runs}, {RunnerKind.SSH_EXEC, RunnerKind.OMP})

    def _port_boot_fixture(self) -> tuple[SimpleNamespace, object]:
        bare, src = _init_bare_and_source(self.tmp)
        recipe = src / "recipes" / "rag" / "example.yaml"
        recipe.parent.mkdir(parents=True, exist_ok=True)
        recipe.write_text("model: org/example\ndefaults:\n  port: 8010\n", encoding="utf-8")
        _git(src, "add", ".")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Add recipe")
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            recipe_path="recipes/rag/example.yaml",
            spec={
                "support": {
                    "verification_boot": {
                        "recipe_path": "recipes/rag/example.yaml",
                        "node_cost": 1,
                    }
                }
            },
        )
        return cfg, item

    @staticmethod
    def _port_conflict(node_id: str) -> PortConflict:
        return PortConflict(
            node_id=node_id,
            host="198.51.100." + node_id.rsplit("-", 1)[1],
            port=8010,
            holder_kind="host_socket",
            detail='LISTEN *:8010 users:(("beegfs-mgmtd",pid=2044,fd=7))',
        )

    def test_boot_excludes_a_port_conflicted_node(self) -> None:
        cfg, item = self._port_boot_fixture()
        lease = SimpleNamespace(id="lease-support", node_ids=("node-31",))
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = lease
        executor = _StubPortBootExecutor()
        with mock.patch(
            "autofactory.pipeline.support.check_port_conflicts",
            return_value=[self._port_conflict("node-30")],
        ) as port_probe:
            res = self._run(
                cfg,
                item,
                {
                    "verdict": "pass",
                    "checks": [{"name": "boot", "result": "pass", "evidence": "healthy 42s"}],
                    "reason": "the requested boot is healthy",
                },
                lease_manager=lease_manager,
                executor=executor,
            )
        self.assertTrue(res.ok, res.error)
        nodes, port = port_probe.call_args.args[:2]
        self.assertEqual(port, 8010)
        self.assertIn("node-30", {node.node_id for node in nodes})
        self.assertEqual(
            lease_manager.acquire_for_shape.call_args.kwargs["excluded_nodes"], {"node-30"}
        )
        self.assertEqual(executor.seen_nodes, [("node-31",)])
        self.assertEqual(self.db.get_item(item.id).stage, Stage.DONE)

    def test_boot_defers_when_every_candidate_port_conflicts(self) -> None:
        cfg, item = self._port_boot_fixture()
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.side_effect = ConflictError(
            "insufficient free nodes for shape rank_count=1 (available=0: [])"
        )
        executor = _StubPortBootExecutor()
        conflicts = [self._port_conflict(f"node-{i}") for i in range(30, 36)]
        with mock.patch(
            "autofactory.pipeline.support.check_port_conflicts", return_value=conflicts
        ):
            res = self._run(
                cfg,
                item,
                {"verdict": "pass", "checks": [], "reason": "unused"},
                lease_manager=lease_manager,
                executor=executor,
            )
        self.assertTrue(res.ok, res.error)
        self.assertTrue(res.deferred)
        # The deferral names the port and holder, not a generic node shortage.
        self.assertIn("port 8010 already bound on node-30", res.detail)
        self.assertIn("beegfs-mgmtd", res.detail)
        self.assertEqual(
            lease_manager.acquire_for_shape.call_args.kwargs["excluded_nodes"],
            {f"node-{i}" for i in range(30, 36)},
        )
        self.assertEqual(executor.seen_nodes, [])
        lease_manager.release.assert_not_called()
        updated = self.db.get_item(item.id)
        self.assertIs(updated.status, ItemStatus.QUEUED)
        self.assertGreater(updated.next_retry_at, 0.0)

    def test_boot_with_free_serving_ports_acquires_as_before(self) -> None:
        cfg, item = self._port_boot_fixture()
        lease = SimpleNamespace(id="lease-support", node_ids=("node-31",))
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = lease
        executor = _StubPortBootExecutor()
        with mock.patch(
            "autofactory.pipeline.support.check_port_conflicts", return_value=[]
        ) as port_probe:
            res = self._run(
                cfg,
                item,
                {
                    "verdict": "pass",
                    "checks": [{"name": "boot", "result": "pass", "evidence": "healthy 42s"}],
                    "reason": "the requested boot is healthy",
                },
                lease_manager=lease_manager,
                executor=executor,
            )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(port_probe.call_args.args[1], 8010)
        self.assertEqual(
            lease_manager.acquire_for_shape.call_args.kwargs["excluded_nodes"], set()
        )
        self.assertEqual(executor.seen_nodes, [("node-31",)])
        lease_manager.release.assert_called_once_with(
            lease.id, actor="support", reason="support verification finished (healthy)"
        )
        self.assertEqual(self.db.get_item(item.id).stage, Stage.DONE)

    def _override_boot_fixture(self, boot: dict) -> tuple[SimpleNamespace, object]:
        bare, src = _init_bare_and_source(self.tmp)
        for name in ("control", "treated"):
            recipe = src / "recipes" / "explore" / f"{name}.yaml"
            recipe.parent.mkdir(parents=True, exist_ok=True)
            recipe.write_text(f"model: org/{name}\n", encoding="utf-8")
        _git(src, "add", ".")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Add recipes")
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            recipe_path="recipes/explore/control.yaml",
            spec={"support": {"verification_boot": boot}},
        )
        return cfg, item

    def test_one_leg_dict_form_passes_no_options_and_is_byte_compatible(self) -> None:
        """The plain dict is today's shape: an empty sparkrun_opts tuple, one receipt."""
        cfg, item = self._override_boot_fixture(
            {"recipe_path": "recipes/explore/control.yaml", "node_cost": 1}
        )
        lease = SimpleNamespace(id="lease-support", node_ids=("node-31",))
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = lease

        class _Recording:
            def __init__(self) -> None:
                self.opts: list[tuple[str, ...]] = []

            def execute(self, req):
                self.opts.append(tuple(req.sparkrun_opts))
                return ExecutionResult(
                    run_id=req.run_id,
                    status="healthy",
                    task_id="task-support",
                    teardown_clean=True,
                    oom_verdict="clean",
                    watchdog=SimpleNamespace(verdict="healthy", elapsed_s=42.0),
                    harvested_files=(),
                )

        executor = _Recording()
        res = self._run(
            cfg,
            item,
            {"verdict": "pass", "checks": [], "reason": "booted"},
            lease_manager=lease_manager,
            executor=executor,
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(executor.opts, [()])
        receipts = self.db.list_receipts(item_id=item.id)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0].overrides, ())
        self.assertEqual(lease_manager.acquire_for_shape.call_args.kwargs["pin_nodes"], ())

    def test_leg_overrides_reach_the_executor_and_are_recorded_on_the_receipt(self) -> None:
        cfg, item = self._override_boot_fixture(
            {
                "recipe_path": "recipes/explore/control.yaml",
                "node_cost": 1,
                "overrides": ["extra_args=--skip-server-warmup", "--image ref@sha256:abc"],
            }
        )
        lease = SimpleNamespace(id="lease-support", node_ids=("node-31",))
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = lease

        class _Recording:
            def __init__(self) -> None:
                self.opts: list[tuple[str, ...]] = []

            def execute(self, req):
                self.opts.append(tuple(req.sparkrun_opts))
                return ExecutionResult(
                    run_id=req.run_id,
                    status="healthy",
                    task_id="task-support",
                    teardown_clean=True,
                    oom_verdict="clean",
                    watchdog=SimpleNamespace(verdict="healthy", elapsed_s=42.0),
                    harvested_files=(),
                )

        executor = _Recording()
        res = self._run(
            cfg,
            item,
            {"verdict": "pass", "checks": [], "reason": "booted"},
            lease_manager=lease_manager,
            executor=executor,
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(
            executor.opts,
            [("-o", "extra_args=--skip-server-warmup", "--image", "ref@sha256:abc")],
        )
        receipts = self.db.list_receipts(item_id=item.id)
        self.assertEqual(
            receipts[0].overrides,
            ("extra_args=--skip-server-warmup", "--image ref@sha256:abc"),
        )

    def test_pair_boots_two_legs_on_one_lease_and_records_two_receipts(self) -> None:
        """One acquire, two boots on the same host, one release, one receipt per leg."""
        cfg, item = self._override_boot_fixture(
            {
                "node_cost": 1,
                "legs": [
                    {"label": "control", "recipe_path": "recipes/explore/control.yaml"},
                    {
                        "label": "treated",
                        "recipe_path": "recipes/explore/control.yaml",
                        "overrides": ["extra_args=--disable-cuda-graph"],
                    },
                ],
            }
        )
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = SimpleNamespace(
            id="lease-pair", node_ids=("node-31",)
        )
        # The leg's live-lease lookup must find the lease leg one acquired.
        self.db.sync_nodes_from_fleet(cfg.fleet)
        self.db.create_lease(
            holder=f"support:{item.id}",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=("node-31",),
            item_id=item.id,
            permanent=False,
            reason="pair",
            window_name="",
            guardrail_proof=(),
            launch_meta={},
            expires_at=time.time() + 3600.0,
            now=time.time(),
            actor="support",
        )

        class _Recording:
            def __init__(self) -> None:
                self.calls: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

            def execute(self, req):
                self.calls.append(
                    (tuple(req.sparkrun_opts), tuple(n.node_id for n in req.target_nodes))
                )
                return ExecutionResult(
                    run_id=req.run_id,
                    status="healthy",
                    task_id="task-support",
                    teardown_clean=True,
                    oom_verdict="clean",
                    watchdog=SimpleNamespace(verdict="healthy", elapsed_s=42.0),
                    harvested_files=(),
                )

        executor = _Recording()
        res = self._run(
            cfg,
            item,
            {"verdict": "pass", "checks": [], "reason": "pair booted"},
            lease_manager=lease_manager,
            executor=executor,
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(len(executor.calls), 2)
        self.assertEqual(
            executor.calls[0], ((), ("node-31",))
        )
        self.assertEqual(
            executor.calls[1], (("-o", "extra_args=--disable-cuda-graph"), ("node-31",))
        )
        lease_manager.acquire_for_shape.assert_not_called()
        lease_manager.release.assert_called_once()
        receipts = self.db.list_receipts(item_id=item.id)
        self.assertEqual(len(receipts), 2)
        self.assertEqual(
            sorted(r.overrides for r in receipts),
            [(), ("extra_args=--disable-cuda-graph",)],
        )
        self.assertEqual(
            sorted({r.receipt_dir.rsplit("/", 1)[-1] for r in receipts}),
            ["leg-control", "leg-treated"],
        )

    def test_exclusive_pair_releases_between_legs_and_runs_both_unattended(self) -> None:
        """An exclusive window lets go after each leg; the next leg boots with no approval."""
        cfg, item = self._override_boot_fixture(
            {
                "node_cost": 1,
                "exclusive": True,
                "legs": [
                    {"label": "control", "recipe_path": "recipes/explore/control.yaml"},
                    {
                        "label": "treated",
                        "recipe_path": "recipes/explore/control.yaml",
                        "overrides": ["extra_args=--disable-cuda-graph"],
                    },
                ],
            }
        )
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = SimpleNamespace(
            id="lease-pair", node_ids=("node-31",)
        )
        self.db.sync_nodes_from_fleet(cfg.fleet)
        self.db.create_lease(
            holder=f"support:{item.id}",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=("node-31",),
            item_id=item.id,
            permanent=False,
            reason="pair",
            window_name="",
            guardrail_proof=(),
            launch_meta={},
            expires_at=time.time() + 3600.0,
            now=time.time(),
            actor="support",
        )
        calls: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

        class _Recording:
            def execute(self, req):
                calls.append(
                    (tuple(req.sparkrun_opts), tuple(n.node_id for n in req.target_nodes))
                )
                return ExecutionResult(
                    run_id=req.run_id,
                    status="healthy",
                    task_id="task-support",
                    teardown_clean=True,
                    oom_verdict="clean",
                    watchdog=SimpleNamespace(verdict="healthy", elapsed_s=42.0),
                    harvested_files=(),
                )

        res = self._run(
            cfg,
            item,
            {"verdict": "pass", "checks": [], "reason": "pair booted"},
            lease_manager=lease_manager,
            executor=_Recording(),
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(len(calls), 2)
        self.assertEqual(lease_manager.release.call_count, 2)
        self.assertEqual(len(self.db.list_receipts(item_id=item.id)), 2)

    def _pair_boot(self):
        """A verifying card whose two-leg boot runs on one already-held node."""
        cfg, item = self._override_boot_fixture(
            {
                "node_cost": 1,
                "legs": [
                    {"label": "control", "recipe_path": "recipes/explore/control.yaml"},
                    {
                        "label": "treated",
                        "recipe_path": "recipes/explore/control.yaml",
                        "overrides": ["extra_args=--disable-cuda-graph"],
                    },
                ],
            }
        )
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = SimpleNamespace(
            id="lease-pair", node_ids=("node-31",)
        )
        self.db.sync_nodes_from_fleet(cfg.fleet)
        self.db.create_lease(
            holder=f"support:{item.id}",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=("node-31",),
            item_id=item.id,
            permanent=False,
            reason="pair",
            window_name="",
            guardrail_proof=(),
            launch_meta={},
            expires_at=time.time() + 3600.0,
            now=time.time(),
            actor="support",
        )
        executor = _RecordingBootExecutor()
        return cfg, item, lease_manager, executor

    def _boot(self, cfg, item, lease_manager, executor):
        return _run_support_boot(
            self.db,
            cfg,
            item,
            lease_manager=lease_manager,
            executor=executor,
            repo_dir=Path(cfg.app.paths.repo_dir),
            receipts_root=self.tmp / "state" / "receipts",
            logs_url="",
            actor="support",
        )

    def test_a_paused_verifying_pass_consumes_the_pair_boot(self) -> None:
        """The 05:34 re-boot: a re-dispatch after the boot must not boot again."""
        cfg, item, lease_manager, executor = self._pair_boot()
        paused = self._run(
            cfg,
            item,
            {"verdict": "pass", "checks": [], "reason": "pair booted"},
            lease_manager=lease_manager,
            executor=executor,
            is_paused=lambda: True,
        )
        self.assertEqual(paused.exec_status, "paused")
        self.assertEqual(len(executor.seen_opts), 2)
        requeued = self.db.get_item(item.id)
        self.assertEqual(
            (requeued.stage, requeued.status), (Stage.VERIFYING, ItemStatus.QUEUED)
        )
        consumed = requeued.spec["support"]["verification_boot"]["consumed"]
        self.assertEqual(
            sorted(consumed["receipt_ids"]),
            sorted(r.id for r in self.db.list_receipts(item_id=item.id)),
        )

        redispatched = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        again = self._run(
            cfg,
            redispatched,
            {"verdict": "pass", "checks": [], "reason": "already measured"},
            lease_manager=lease_manager,
            executor=executor,
            is_paused=lambda: False,
        )
        self.assertTrue(again.ok, again.error)
        self.assertEqual(len(executor.seen_opts), 2)
        self.assertEqual(len(self.db.list_receipts(item_id=item.id)), 2)

    def test_a_requeue_mid_pair_resumes_at_the_missing_leg(self) -> None:
        """A pause between legs measures only the leg still missing."""
        cfg, item, lease_manager, executor = self._pair_boot()
        real_leg = support_mod._run_support_boot_leg

        def interrupted(db_, cfg_, item_, **kwargs):
            if (kwargs.get("boot") or {}).get("label") == "treated":
                return _BootOutcome(
                    status="failed", error_class="interrupted", error="paused mid-pair"
                )
            return real_leg(db_, cfg_, item_, **kwargs)

        with mock.patch.object(support_mod, "_run_support_boot_leg", new=interrupted):
            first = self._boot(cfg, item, lease_manager, executor)
        self.assertEqual(first.status, "failed")
        progress = self.db.get_item(item.id).spec["support"][
            "verification_boot_progress"
        ]
        self.assertEqual(list(progress["leg_receipts"]), ["control"])
        self.assertEqual(len(executor.seen_opts), 1)

        executor.seen_opts.clear()
        executor.seen_nodes.clear()
        resumed = self.db.get_item(item.id)
        second = self._boot(cfg, resumed, lease_manager, executor)
        self.assertEqual(second.status, "ok")
        self.assertEqual(executor.seen_opts, [("-o", "extra_args=--disable-cuda-graph")])
        self.assertEqual(executor.seen_nodes, [("node-31",)])
        self.assertEqual(len(self.db.list_receipts(item_id=item.id)), 2)
        updated = self.db.get_item(item.id)
        self.assertIn("consumed", updated.spec["support"]["verification_boot"])

    def test_a_fresh_pair_boot_is_consumed_once_both_legs_land(self) -> None:
        cfg, item, lease_manager, executor = self._pair_boot()
        outcome = self._boot(cfg, item, lease_manager, executor)
        self.assertEqual(outcome.status, "ok")
        self.assertEqual(outcome.exec_status, "healthy")
        self.assertEqual(len(executor.seen_opts), 2)
        updated = self.db.get_item(item.id)
        consumed = updated.spec["support"]["verification_boot"]["consumed"]
        self.assertEqual(
            sorted(consumed["receipt_ids"]),
            sorted(r.id for r in self.db.list_receipts(item_id=item.id)),
        )
        progress = updated.spec["support"]["verification_boot_progress"]
        self.assertEqual(sorted(progress["leg_receipts"]), ["control", "treated"])
        self.assertEqual(progress["pinned_hosts"], ["node-31"])

    def test_a_card_without_the_consumed_marker_reboots_the_pair(self) -> None:
        """Negative control: the pre-fix spec shape still boots on every dispatch."""
        cfg, item, lease_manager, executor = self._pair_boot()
        self.assertEqual(self._boot(cfg, item, lease_manager, executor).status, "ok")
        legacy = self.db.get_item(item.id).spec
        legacy["support"].pop("verification_boot_progress", None)
        legacy["support"]["verification_boot"].pop("consumed", None)
        self.db.update_item(item.id, spec=legacy, actor="test")

        executor.seen_opts.clear()
        again = self._boot(cfg, self.db.get_item(item.id), lease_manager, executor)
        self.assertEqual(again.status, "ok")
        self.assertEqual(len(executor.seen_opts), 2)

    def test_pair_with_identical_legs_is_refused(self) -> None:
        cfg, item = self._override_boot_fixture(
            {
                "node_cost": 1,
                "legs": [
                    {"label": "a", "recipe_path": "recipes/explore/control.yaml"},
                    {"label": "b", "recipe_path": "recipes/explore/control.yaml"},
                ],
            }
        )
        lease_manager = mock.Mock()
        executor = mock.Mock()
        res = self._run(
            cfg,
            item,
            {"verdict": "pass", "checks": [], "reason": "unused"},
            lease_manager=lease_manager,
            executor=executor,
        )
        self.assertFalse(res.ok)
        self.assertIn("identical", res.error)
        lease_manager.acquire_for_shape.assert_not_called()
        executor.execute.assert_not_called()

    def test_a_bad_override_is_refused_before_any_lease(self) -> None:
        cfg, item = self._override_boot_fixture(
            {
                "recipe_path": "recipes/explore/control.yaml",
                "node_cost": 1,
                "overrides": ["not-a-flag-or-kv"],
            }
        )
        lease_manager = mock.Mock()
        executor = mock.Mock()
        res = self._run(
            cfg,
            item,
            {"verdict": "pass", "checks": [], "reason": "unused"},
            lease_manager=lease_manager,
            executor=executor,
        )
        self.assertFalse(res.ok)
        self.assertIn("neither -flag nor key=value", res.error)
        lease_manager.acquire_for_shape.assert_not_called()
        executor.execute.assert_not_called()

    def _memory_growth_item(self, src: Path) -> tuple[SimpleNamespace, object]:
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        recipe = src / MEMORY_GROWTH_RECIPE
        recipe.parent.mkdir(parents=True, exist_ok=True)
        recipe.write_text("model: org/example\n", encoding="utf-8")
        _git(src, "add", ".")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Add measurement arm")
        item = self._running(
            Stage.VERIFYING,
            recipe_path=MEMORY_GROWTH_RECIPE,
            spec={
                "support": {
                    "verification_boot": {
                        "recipe_path": MEMORY_GROWTH_RECIPE,
                        "node_cost": 1,
                    }
                }
            },
        )
        return cfg, item

    def test_memory_growth_boot_refuses_a_daemon_without_the_ready_transport(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg, item = self._memory_growth_item(src)
        lease = SimpleNamespace(id="lease-support", node_ids=("node-31",))
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = lease

        class _OldExecutor:
            def execute(self, req):
                raise AssertionError("booted a measurement arm with no way to sample it")

        res = self._run(
            cfg,
            item,
            {"verdict": "pass", "checks": [], "reason": "unused"},
            lease_manager=lease_manager,
            executor=_OldExecutor(),
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.error_class, "daemon_restart_required")
        # The refusal must not leak the four-node lease or leave the stage run open.
        lease_manager.release.assert_called_once()
        runs = [r for r in self.db.list_stage_runs(item_id=item.id) if r.runner_kind is RunnerKind.SSH_EXEC]
        self.assertEqual([r.status for r in runs], ["failed"])
        self.assertEqual(runs[0].error_class, "daemon_restart_required")

    def test_memory_growth_boot_requires_and_records_the_measurement(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg, item = self._memory_growth_item(src)
        lease = SimpleNamespace(id="lease-support", node_ids=("node-31",))
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = lease

        class _MeasuringExecutor:
            supports_ready_transport = True

            def execute(self, req):
                result = req.on_ready(
                    SimpleNamespace(
                        endpoint="http://127.0.0.1:8000",
                        rank_containers=(),
                        local_receipt_dir=req.local_receipt_dir,
                        transport=object(),
                    )
                )
                return ExecutionResult(
                    run_id=req.run_id,
                    status="healthy",
                    task_id="task-support",
                    teardown_clean=True,
                    oom_verdict="clean",
                    watchdog=SimpleNamespace(verdict="healthy", elapsed_s=42.0),
                    harvested_files=(),
                    callback_result=result,
                )

        measured = {
            "kind": "memory-growth",
            "ok": True,
            "bounded": True,
            "validity": {"valid": True, "reason": "", "requests": []},
        }
        with mock.patch(
            "autofactory.pipeline.support._measure_memory_growth", return_value=measured
        ) as run_measure:
            res = self._run(
                cfg,
                item,
                {"verdict": "pass", "checks": [], "reason": "the serve plateaued"},
                lease_manager=lease_manager,
                executor=_MeasuringExecutor(),
            )
        self.assertTrue(res.ok, res.error)
        run_measure.assert_called_once()
        # The pre-registered constants, not the item, size the experiment.
        self.assertEqual(run_measure.call_args.args[1]["repeats"], 10)
        receipts = self.db.list_receipts(item_id=item.id)
        self.assertTrue(receipts[0].measured)
        self.assertEqual(
            receipts[0].metrics_status["measurement_validity"]["valid"], True
        )
        runs = [r for r in self.db.list_stage_runs(item_id=item.id) if r.runner_kind is RunnerKind.SSH_EXEC]
        self.assertEqual(runs[0].output["measurement"], measured)

    def test_memory_growth_boot_refuses_an_invalid_series(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        cfg, item = self._memory_growth_item(src)
        lease = SimpleNamespace(id="lease-support", node_ids=("node-31",))
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = lease

        class _MeasuringExecutor:
            supports_ready_transport = True

            def execute(self, req):
                return ExecutionResult(
                    run_id=req.run_id,
                    status="healthy",
                    task_id="task-support",
                    teardown_clean=True,
                    oom_verdict="clean",
                    watchdog=SimpleNamespace(verdict="healthy", elapsed_s=42.0),
                    harvested_files=(),
                    callback_result=req.on_ready(
                        SimpleNamespace(
                            endpoint="http://127.0.0.1:8000",
                            rank_containers=(),
                            local_receipt_dir=req.local_receipt_dir,
                            transport=object(),
                        )
                    ),
                )

        vacuous = {
            "kind": "memory-growth",
            "ok": True,
            "bounded": True,
            "validity": {
                "valid": False,
                "reason": "every repeat was a prefix-cache hit",
                "requests": [],
            },
        }
        with mock.patch(
            "autofactory.pipeline.support._measure_memory_growth", return_value=vacuous
        ):
            res = self._run(
                cfg,
                item,
                {"verdict": "pass", "checks": [], "reason": "unused"},
                lease_manager=lease_manager,
                executor=_MeasuringExecutor(),
            )
        self.assertFalse(res.ok)
        self.assertEqual(res.error_class, "measurement_invalid")
        receipts = self.db.list_receipts(item_id=item.id)
        self.assertFalse(receipts[0].measured)
        self.assertEqual(
            receipts[0].metrics_status["measurement_validity"]["valid"], False
        )
        runs = [r for r in self.db.list_stage_runs(item_id=item.id) if r.runner_kind is RunnerKind.SSH_EXEC]
        self.assertEqual(runs[0].status, "failed")
        self.assertEqual(runs[0].error_class, "measurement_invalid")

    def test_memory_growth_validity_rejects_an_all_cached_series(self) -> None:
        # The 2026-12-07 run verbatim: one cold prefill, then ten full cache hits.
        entries = [(982805, 20482)] + [(982805, 982804)] * 10
        verdict = _memory_growth_validity(entries, 10)
        self.assertFalse(verdict["valid"])
        self.assertIn("prefix-cache hit", verdict["reason"])

    def test_memory_growth_validity_accepts_a_mixed_series(self) -> None:
        entries = [
            (983160, 20482),
            (983160, 982804),
            (983160, 983060),
            (983160, 982804),
        ]
        verdict = _memory_growth_validity(entries, 3)
        self.assertTrue(verdict["valid"], verdict["reason"])
        self.assertEqual(verdict["requests"][2]["new_tokens"], 100)

    def test_memory_growth_serve_log_parse(self) -> None:
        log = (
            "req 2 session 1883884883017729: prompt 20485 (cached 0), completion 11, stop\n"
            "req 3 session 1883884883017730: prompt 982805 (cached 20482), completion 11, stop\n"
            "req 4 session 1883884883017730: prompt 982805 (cached 982804), completion 11, stop\n"
        )
        self.assertEqual(
            _memory_growth_serve_cached(log),
            [(20485, 0), (982805, 20482), (982805, 982804)],
        )

    def test_prelease_asset_probe_waits_on_deduped_download_card(self) -> None:
        recipe = Path(self.tmp) / "arm.yaml"
        recipe.write_text(
            "recipe_version: '2'\n"
            "model: IteraCompute/flung-8b-MXFP4\n"
            "model_revision: 62d98b133b7cc47304e36813eaa4270be5c0548d\n",
            encoding="utf-8",
        )
        item = self._running(Stage.VERIFYING)
        probe = lambda _repo, _rev: SnapshotCheckResult(
            node_id="node-31",
            host="spark-31",
            snapshot_path="/mnt/beegfs/huggingface/hub/models--IteraCompute--flung-8b-MXFP4/snapshots/x",
            status="missing",
            detail="snapshot directory absent",
        )
        outcome = support_mod._waiting_asset_outcome(
            self.db,
            _cfg(self.tmp),
            item,
            recipe_file=recipe,
            asset_probe=probe,
            actor="support",
        )
        assert outcome is not None
        self.assertEqual(outcome.status, "waiting_asset")
        self.assertIn("asset acquisition", outcome.detail)
        asset = self.db.find_live_asset_item(
            "download:IteraCompute/flung-8b-MXFP4@62d98b133b7cc47304e36813eaa4270be5c0548d"
        )
        assert asset is not None
        self.assertEqual(asset.kind, ItemKind.ASSET)
        self.assertEqual(outcome.asset_item_id, asset.id)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(self.db.get_item(item.id).retry_count, 0)
        # A second consumer/leg reuses the same card.
        again = support_mod._waiting_asset_outcome(
            self.db,
            _cfg(self.tmp),
            item,
            recipe_file=recipe,
            asset_probe=probe,
            actor="support",
        )
        assert again is not None
        live = [
            it
            for it in self.db.list_items(kind=ItemKind.ASSET)
            if it.stage not in (Stage.DONE, Stage.RETIRED)
        ]
        self.assertEqual(len(live), 1)

    def test_memory_growth_reads_the_harvested_serve_log_path(self) -> None:
        # The container's stdout is not the serve log; the executor harvests
        # /tmp/sparkrun_serve.log, so the gate must read that same file.
        seen: list[str] = []

        class _Transport:
            def __init__(self, ok: bool) -> None:
                self.ok = ok

            def run(self, node, command, *, timeout=30.0, stdin_text=None):
                seen.append(command)
                return SimpleNamespace(ok=self.ok, stdout="req 1 session 1: prompt 5 (cached 0), completion 1, stop\n")

        rank = SimpleNamespace(node="node-31", container="sparkrun_x_node_0")
        log = _memory_growth_serve_log(rank, _Transport(True))
        self.assertIn("prompt 5 (cached 0)", log)
        self.assertIn("cat /tmp/sparkrun_serve.log", seen[0])
        self.assertIn("docker exec -i sparkrun_x_node_0", seen[0])
        self.assertEqual(_memory_growth_serve_log(rank, _Transport(False)), "")

    def test_memory_growth_admission_reports_a_cap_not_reached(self) -> None:
        # The 2026-12-07 run verbatim: one cold prefill admits 962,482 new
        # tokens, then ten nonce tails admit ~1,969 each — far under 4 GiB.
        entries = [{"prompt_tokens": 982964, "cached_tokens": 20482, "new_tokens": 962482}]
        entries += [
            {"prompt_tokens": 982961, "cached_tokens": 980992, "new_tokens": 1969}
        ] * 10
        admission = _memory_growth_admission(entries, 4.0)
        self.assertFalse(admission["cap_reached"])
        self.assertEqual(admission["admitted_tokens_total"], 962482 + 1969 * 10)
        self.assertEqual(admission["per_repeat"][0]["admitted_tokens"], 962482)
        self.assertLess(admission["admitted_bytes_total"], admission["cap_bytes"])
        bounded, verdict = _memory_growth_cap_verdict(
            admission, {"node-31": {"within_cap": True, "peak_growth_gib": 0.243}}, 4.0
        )
        self.assertFalse(bounded)
        self.assertIn("cap not reached", verdict)
        self.assertNotIn("confirmed", verdict)

    def test_memory_growth_admission_marks_a_reached_cap(self) -> None:
        rate = max(MEMORY_GROWTH_ENGRAM_BYTES_PER_TOKEN)
        admitted = (4 * 1024**3) // rate + 1
        admission = _memory_growth_admission(
            [{"prompt_tokens": admitted, "cached_tokens": 0, "new_tokens": admitted}], 4.0
        )
        self.assertTrue(admission["cap_reached"])
        bounded, verdict = _memory_growth_cap_verdict(
            admission, {"node-31": {"within_cap": True, "peak_growth_gib": 3.8}}, 4.0
        )
        self.assertTrue(bounded)
        self.assertIn("cap confirmed", verdict)

    def test_memory_growth_stats_separate_a_plateau_from_a_climb(self) -> None:
        def series(*values: float) -> list[dict[str, object]]:
            return [{"t_s": float(i * 5), "mem_available_gib": v} for i, v in enumerate(values)]

        plateau = _memory_growth_rank_stats(series(100.0, 97.5, 96.2, 96.0, 96.1), 100.0, 4.0)
        self.assertTrue(plateau["within_cap"])
        self.assertTrue(plateau["plateau_reached"])
        climb = _memory_growth_rank_stats(series(100.0, 98.0, 96.0, 94.0, 92.0), 100.0, 4.0)
        self.assertFalse(climb["within_cap"])
        self.assertFalse(climb["plateau_reached"])

    def test_verifying_boot_reuses_a_held_lease(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        recipe = src / "recipes" / "explore" / "example.yaml"
        recipe.parent.mkdir(parents=True, exist_ok=True)
        recipe.write_text("model: org/example\n", encoding="utf-8")
        _git(src, "add", ".")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Add recipe")
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            recipe_path="recipes/explore/example.yaml",
            spec={
                "support": {
                    "verification_boot": {
                        "recipe_path": "recipes/explore/example.yaml",
                        "node_cost": 1,
                    }
                }
            },
        )
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        held = self.db.create_lease(
            holder=f"support:{item.id}",
            purpose=LeasePurpose.MANUAL,
            node_ids=("node-32",),
            item_id=item.id,
            expires_at=time.time() + 3600,
            actor="operator",
        )
        seen_nodes: list[tuple[str, ...]] = []

        class _StubExecutor:
            def execute(self, req):
                seen_nodes.append(tuple(node.node_id for node in req.target_nodes))
                return ExecutionResult(
                    run_id=req.run_id,
                    status="healthy",
                    task_id="task-support",
                    teardown_clean=True,
                    oom_verdict="clean",
                    watchdog=SimpleNamespace(verdict="healthy", elapsed_s=42.0),
                    harvested_files=(),
                )

        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.side_effect = AssertionError(
            "acquired a second lease beside the approved reservation"
        )
        res = self._run(
            cfg,
            item,
            {
                "verdict": "pass",
                "checks": [{"name": "boot", "result": "pass", "evidence": "healthy 42s"}],
                "reason": "the reserved boot is healthy",
            },
            lease_manager=lease_manager,
            executor=_StubExecutor(),
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(seen_nodes, [("node-32",)])
        lease_manager.release.assert_called_once_with(
            held.id, actor="support", reason="support verification finished (healthy)"
        )
        self.assertEqual(self.db.get_item(item.id).stage, Stage.DONE)

    def _boot_fixture(self, *, node_cost: int = 1):
        bare, src = _init_bare_and_source(self.tmp)
        recipe = src / "recipes" / "explore" / "example.yaml"
        recipe.parent.mkdir(parents=True, exist_ok=True)
        recipe.write_text("model: org/example\n", encoding="utf-8")
        _git(src, "add", ".")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Add recipe")
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            recipe_path="recipes/explore/example.yaml",
            node_cost=node_cost,
            tp=node_cost,
            spec={
                "support": {
                    "verification_boot": {
                        "recipe_path": "recipes/explore/example.yaml",
                        "node_cost": node_cost,
                    }
                }
            },
        )
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        return cfg, item

    def test_verifying_boot_missing_checkpoint_returns_to_authoring(self) -> None:
        cfg, item = self._boot_fixture(node_cost=1)
        lease = SimpleNamespace(id="lease-support", node_ids=("node-31",))
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = lease

        test_db = self.db

        class _MissingCheckpointExecutor:
            def execute(self, req):
                # A pair boot persists leg-1 progress before leg 2 runs, bumping
                # the item version after the dispatch snapshot was read.
                fresh = test_db.get_item(item.id)
                test_db.update_item(
                    fresh.id,
                    expected_version=fresh.version,
                    spec=fresh.spec,
                    actor="test",
                )
                return ExecutionResult(
                    run_id=req.run_id,
                    status="preflight_failed",
                    detail=(
                        "BeeGFS snapshot preflight failed: node-31 missing "
                        "(snapshot directory absent)"
                    ),
                    preflight=PreflightResult(
                        ok=False,
                        status="cache_unhealthy",
                        detail="BeeGFS snapshot preflight failed",
                        snapshots=(
                            SnapshotCheckResult(
                                node_id="node-31",
                                host="198.51.100.31",
                                snapshot_path="/mnt/beegfs/model",
                                status="missing",
                                detail="snapshot directory absent",
                            ),
                        ),
                    ),
                    teardown_clean=True,
                    oom_verdict="unknown",
                )

        res = self._run(
            cfg,
            item,
            {"verdict": "pass", "checks": [], "reason": "unused"},
            lease_manager=lease_manager,
            executor=_MissingCheckpointExecutor(),
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.AUTHORING, ItemStatus.QUEUED))
        self.assertEqual(updated.retry_count, 0)
        self.assertNotIn("verification_boot", updated.spec["support"])
        self.assertNotIn("verification_boot_progress", updated.spec["support"])
        lease_manager.release.assert_called_once_with(
            lease.id, actor="support", reason="support verification finished (preflight_failed)"
        )

    def _asset_probe(self, status: str = "missing"):
        return lambda _repo, _rev: SnapshotCheckResult(
            node_id="node-31",
            host="spark-31",
            snapshot_path="/mnt/beegfs/model",
            status=status,
            detail="snapshot directory absent",
        )

    def _waiting_boot_fixture(self):
        bare, src = _init_bare_and_source(self.tmp)
        revision = "d" * 40
        recipe = src / "recipes" / "explore" / "asset-wait.yaml"
        recipe.parent.mkdir(parents=True, exist_ok=True)
        recipe.write_text(
            "model: org/asset-wait\n"
            f"model_revision: {revision}\n",
            encoding="utf-8",
        )
        _git(src, "add", ".")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Add asset recipe")
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            recipe_path="recipes/explore/asset-wait.yaml",
            spec={
                "support": {
                    "verification_boot": {
                        "recipe_path": "recipes/explore/asset-wait.yaml",
                        "node_cost": 1,
                    }
                }
            },
        )
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        return cfg, item, revision

    def test_prelease_probe_waits_on_asset_card_without_lease_or_attempt(self) -> None:
        cfg, item, revision = self._waiting_boot_fixture()
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.side_effect = AssertionError("leased before asset probe")
        executor = mock.Mock()
        executor.execute.side_effect = AssertionError("executed after asset probe miss")
        res = self._run(
            cfg,
            item,
            {"verdict": "pass", "checks": [], "reason": "unused"},
            lease_manager=lease_manager,
            executor=executor,
            asset_probe=self._asset_probe("missing"),
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.exec_status, "waiting_asset")
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.VERIFYING, ItemStatus.QUEUED))
        self.assertEqual(updated.retry_count, 0)
        lease_manager.acquire_for_shape.assert_not_called()
        executor.execute.assert_not_called()
        self.assertEqual(self.db.list_stage_runs(item_id=item.id), [])
        asset = self.db.find_live_asset_item(
            f"download:org/asset-wait@{revision}"
        )
        assert asset is not None
        self.assertIn(item.id, self.db.get_blocked(asset.id))
        # Dedup: a second dispatch reuses the same live card.
        self.db.transition_item(
            updated.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        self._run(
            cfg,
            self.db.get_item(item.id),
            {"verdict": "pass", "checks": [], "reason": "unused"},
            lease_manager=lease_manager,
            executor=executor,
            asset_probe=self._asset_probe("missing"),
        )
        live = [
            it
            for it in self.db.list_items(kind=ItemKind.ASSET)
            if it.stage not in (Stage.DONE, Stage.RETIRED)
        ]
        self.assertEqual(len(live), 1)

    def test_post_preflight_missing_checkpoint_waits_on_asset_card(self) -> None:
        cfg, item, revision = self._waiting_boot_fixture()
        lease = SimpleNamespace(id="lease-support", node_ids=("node-31",))
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = lease

        class _MissingCheckpointExecutor:
            def execute(self, req):
                return ExecutionResult(
                    run_id=req.run_id,
                    status="preflight_failed",
                    detail="BeeGFS snapshot preflight failed: missing",
                    preflight=PreflightResult(
                        ok=False,
                        status="cache_unhealthy",
                        detail="BeeGFS snapshot preflight failed",
                        snapshots=(
                            SnapshotCheckResult(
                                node_id="node-31",
                                host="198.51.100.31",
                                snapshot_path="/mnt/beegfs/model",
                                status="missing",
                                detail="snapshot directory absent",
                            ),
                        ),
                    ),
                    teardown_clean=True,
                    oom_verdict="unknown",
                )

        res = self._run(
            cfg,
            item,
            {"verdict": "pass", "checks": [], "reason": "unused"},
            lease_manager=lease_manager,
            executor=_MissingCheckpointExecutor(),
            # The probe misses only when called; force_missing handles the rest.
            asset_probe=self._asset_probe("pool_unhealthy"),
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.VERIFYING, ItemStatus.QUEUED))
        self.assertEqual(updated.retry_count, 0)
        self.assertIn("verification_boot", updated.spec["support"])
        asset = self.db.find_live_asset_item(
            f"download:org/asset-wait@{revision}"
        )
        assert asset is not None
        lease_manager.release.assert_called_once_with(
            lease.id, actor="support", reason="support verification finished (preflight_failed)"
        )

    def test_prelease_pool_unhealthy_keeps_environment_path(self) -> None:
        cfg, item, _revision = self._waiting_boot_fixture()
        outcome = support_mod._waiting_asset_outcome(
            self.db,
            cfg,
            item,
            recipe_file=Path(cfg.app.paths.repo_dir) / "recipes/explore/asset-wait.yaml",
            asset_probe=self._asset_probe("pool_unhealthy"),
            actor="support",
        )
        self.assertIsNone(outcome)
        self.assertEqual(self.db.list_items(kind=ItemKind.ASSET), [])

    def test_verifying_boot_reserves_free_nodes_without_an_approval(self) -> None:
        cfg, item = self._boot_fixture(node_cost=4)
        executor = _RecordingBootExecutor()
        res = self._run(
            cfg,
            item,
            {
                "verdict": "pass",
                "checks": [{"name": "boot", "result": "pass", "evidence": "healthy 42s"}],
                "reason": "the boot is healthy",
            },
            lease_manager=LeaseManager(self.db, make_test_fleet_config()),
            executor=executor,
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(len(executor.seen_nodes), 1)
        self.assertEqual(len(executor.seen_nodes[0]), 4)
        # The memory-risky shape is placed away from the protected head node.
        self.assertNotIn("node-30", executor.seen_nodes[0])
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertEqual(self.db.get_item(item.id).stage, Stage.DONE)

    def test_verifying_boot_leaves_fenced_nodes_alone(self) -> None:
        cfg, item = self._boot_fixture(node_cost=4)
        manager = LeaseManager(self.db, make_test_fleet_config())
        for node_id in ("node-33", "node-34", "node-35"):
            manager.fence(
                [node_id],
                workload="production serve",
                reason="fence the serving nodes",
                actor="operator",
            )
        executor = _RecordingBootExecutor()
        res = self._run(
            cfg,
            item,
            {"verdict": "pass", "checks": [], "reason": "unused"},
            lease_manager=manager,
            executor=executor,
        )
        self.assertTrue(res.ok, res.error)
        self.assertTrue(res.deferred)
        self.assertEqual(executor.seen_nodes, [])
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        active = self.db.list_active_leases()
        self.assertEqual([lease.purpose for lease in active], [LeasePurpose.FENCE] * 3)

    def test_verifying_boot_re_creates_an_expired_reservation(self) -> None:
        cfg, item = self._boot_fixture(node_cost=4)
        stale = self.db.create_lease(
            holder=f"support:{item.id}",
            purpose=LeasePurpose.MANUAL,
            node_ids=("node-31", "node-32", "node-33", "node-34"),
            item_id=item.id,
            expires_at=time.time() - 60,
            actor="operator",
        )
        executor = _RecordingBootExecutor()
        res = self._run(
            cfg,
            item,
            {
                "verdict": "pass",
                "checks": [{"name": "boot", "result": "pass", "evidence": "healthy 42s"}],
                "reason": "the boot is healthy",
            },
            lease_manager=LeaseManager(self.db, make_test_fleet_config()),
            executor=executor,
        )
        self.assertTrue(res.ok, res.error)
        self.assertTrue(self.db.get_lease(stale.id).released_at)
        self.assertEqual(len(executor.seen_nodes), 1)
        self.assertEqual(len(executor.seen_nodes[0]), 4)
        self.assertNotIn("node-30", executor.seen_nodes[0])
        self.assertEqual(self.db.get_item(item.id).stage, Stage.DONE)

    def test_dirty_boot_teardown_keeps_the_lease(self) -> None:
        bare, src = _init_bare_and_source(self.tmp)
        recipe = src / "recipes" / "explore" / "example.yaml"
        recipe.parent.mkdir(parents=True, exist_ok=True)
        recipe.write_text("model: org/example\n", encoding="utf-8")
        _git(src, "add", ".")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Add recipe")
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self._running(
            Stage.VERIFYING,
            recipe_path="recipes/explore/example.yaml",
            spec={
                "support": {
                    "verification_boot": {
                        "recipe_path": "recipes/explore/example.yaml",
                        "node_cost": 1,
                    }
                }
            },
        )
        lease = SimpleNamespace(id="lease-support", node_ids=("node-31",))
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = lease

        class _StubExecutor:
            def execute(self, req):
                return ExecutionResult(
                    run_id=req.run_id,
                    status="healthy",
                    teardown_clean=False,
                    teardown_errors=("survivor container",),
                )

        res = self._run(
            cfg,
            item,
            {"verdict": "pass", "checks": [], "reason": "unused"},
            lease_manager=lease_manager,
            executor=_StubExecutor(),
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.error_class, "teardown_dirty")
        lease_manager.release.assert_not_called()

    def test_episode_cost_bound_parks_without_an_omp_turn(self) -> None:
        cfg = _cfg(self.tmp)
        item = self._running(Stage.RESEARCHING)
        for idx in range(3):
            self._add_spend(item, Stage.RESEARCHING, idx + 1, 4.0)
        omp = mock.Mock()
        res = run_support_stage(
            self.db,
            cfg,
            omp,
            item,
            repo_dir=self.repo,
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )
        omp.run_stage.assert_not_called()
        self.assertTrue(res.ok)
        retired = self.db.get_item(item.id)
        self.assertEqual(retired.status, ItemStatus.RETIRED)
        self.assertEqual(
            retired.spec["support"]["verdict"],
            "technical_budget_exhausted:loop_bound",
        )
        # The bound names the spend and records the class the repair table knows.
        self.assertEqual(retired.spec["support"]["failure_class"], "loop_bound")
        self.assertEqual(
            retired.spec["support"]["budget_exhausted"]["code"],
            "technical_budget_exhausted:loop_bound",
        )

    def test_agent_advance_does_not_reset_the_cost_episode(self) -> None:
        cfg = _cfg(self.tmp)
        item = self._running(Stage.RESEARCHING)
        for idx in range(3):
            self._add_spend(item, Stage.RESEARCHING, idx + 1, 4.0)
        self.db.append_event(
            "item",
            item.id,
            "item.transitioned",
            actor="fit",
            payload={"to_status": "queued", "reason": "stage succeeded"},
        )
        omp = mock.Mock()
        run_support_stage(
            self.db,
            cfg,
            omp,
            item,
            repo_dir=self.repo,
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )
        omp.run_stage.assert_not_called()
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.RETIRED)

    def test_self_repair_gate_does_not_restart_the_cost_episode(self) -> None:
        cfg = _cfg(self.tmp)
        item = self._running(Stage.RESEARCHING)
        for idx in range(3):
            self._add_spend(item, Stage.RESEARCHING, idx + 1, 4.0)
        self.db.append_event(
            "item",
            item.id,
            "item.transitioned",
            actor="operator",
            payload={"to_status": "queued", "reason": "self-repair: loop_bound"},
        )
        self.db.append_event(
            "gate",
            "gate-self-repair",
            "gate.resolved",
            actor="operator",
            payload={
                "item_id": item.id,
                "decision": "approved",
                "note": "self-repair: loop_bound",
            },
        )
        omp = mock.Mock()
        run_support_stage(
            self.db,
            cfg,
            omp,
            item,
            repo_dir=self.repo,
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )
        omp.run_stage.assert_not_called()
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.RETIRED)

    def test_operator_transition_restarts_the_cost_episode(self) -> None:
        cfg = _cfg(self.tmp)
        item = self._running(Stage.RESEARCHING)
        for idx in range(3):
            self._add_spend(item, Stage.RESEARCHING, idx + 1, 4.0)
        self.db.append_event(
            "item",
            item.id,
            "item.transitioned",
            actor="operator:panel",
            payload={"to_status": "queued", "reason": "retry after the fix"},
        )
        res = self._run(
            cfg,
            item,
            {
                "findings": "fresh evidence",
                "sources": ["https://example.com/fresh"],
                "conclusion": "author the change",
                "next_stage": "authoring",
                "reason": "the reset starts a new episode",
            },
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(self.db.get_item(item.id).stage, Stage.AUTHORING)

    def test_pause_mid_retry_stops_before_a_second_child_and_requeues(self) -> None:
        cfg = _cfg(self.tmp)
        item = self._running(Stage.RESEARCHING)
        omp = mock.Mock()
        omp.transcript_path.return_value = str(self.tmp / "turn.log")
        omp.run_stage.return_value = SimpleNamespace(
            ok=False,
            error_class="nonzero_exit",
            error_detail="reaped mid-turn",
            raw_text="",
            cost_usd=0.0,
            tokens_in=0,
            tokens_out=0,
            transcript_path="",
        )

        checks = {"n": 0}

        def is_paused() -> bool:
            # Attempt 1 starts before the pause; attempt 2 must not spawn a child.
            checks["n"] += 1
            return checks["n"] > 1

        res = run_support_stage(
            self.db,
            cfg,
            omp,
            item,
            repo_dir=self.repo,
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
            is_paused=is_paused,
        )
        self.assertEqual(omp.run_stage.call_count, 1)
        runs = self.db.list_stage_runs(item_id=item.id)
        self.assertEqual([run.status for run in runs], ["paused"])
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.RESEARCHING, ItemStatus.QUEUED))
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        paused_events = [
            event
            for event in self.db.list_recent_events(entity_type="item", entity_id=item.id)
            if event.event_type == "support.paused"
        ]
        self.assertEqual(paused_events[-1].payload["reason"], PAUSE_REQUEUE_REASON)
        self.assertTrue(res.ok)
        self.assertEqual(res.exec_status, "paused")

    def test_daemon_restart_is_a_free_retry_not_an_attempt(self) -> None:
        cfg = _cfg(self.tmp)
        item = self._running(Stage.RESEARCHING)
        result = json.dumps(
            {
                "type": "result",
                "text": json.dumps(
                    {
                        "findings": "fresh evidence",
                        "sources": ["https://example.com/fresh"],
                        "conclusion": "author the change",
                        "next_stage": "authoring",
                        "reason": "the retry produced the payload",
                    }
                ),
                "usage": {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.01},
            }
        )
        counter = self.tmp / "turn-count"
        omp = self.tmp / "omp-restart"
        omp.write_text(
            "#!/bin/sh\n"
            f'count=$(cat "{counter}" 2>/dev/null || echo 0)\n'
            f'count=$((count + 1)); echo "$count" > "{counter}"\n'
            'if [ "$count" -eq 1 ]; then printf "%s\\n" "[Stopped by SIGTERM]"; exit 143; fi\n'
            f"printf '%s\\n' {shlex.quote(result)}\n",
            encoding="utf-8",
        )
        omp.chmod(0o755)
        res = run_support_stage(
            self.db,
            cfg,
            OmpRunner(omp_bin=str(omp)),
            item,
            repo_dir=self.repo,
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
            is_paused=lambda: False,
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(counter.read_text(encoding="utf-8").strip(), "2")
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.AUTHORING, ItemStatus.QUEUED))
        self.assertEqual(updated.retry_count, 0)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertEqual(updated.spec["interruptions"][0]["cause"], "daemon_shutdown")
        runs = self.db.list_stage_runs(item_id=item.id)
        self.assertEqual([run.status for run in runs], ["succeeded"])
        self.assertEqual(runs[-1].output["interruptions"][0]["cause"], "daemon_shutdown")
        events = [
            event
            for event in self.db.list_recent_events(entity_type="item", entity_id=item.id)
            if event.event_type == "support.interrupted"
        ]
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0].payload["retried_free"])

    def test_genuine_failure_still_exhausts_attempts_and_gates(self) -> None:
        """Negative control: without a pause the bounded retry and tier-3 card are unchanged."""
        cfg = _cfg(self.tmp)
        item = self._running(Stage.RESEARCHING)
        omp = mock.Mock()
        omp.transcript_path.return_value = str(self.tmp / "turn.log")
        omp.run_stage.return_value = SimpleNamespace(
            ok=False,
            error_class="nonzero_exit",
            error_detail="reaped mid-turn",
            raw_text="",
            cost_usd=0.0,
            tokens_in=0,
            tokens_out=0,
            transcript_path="",
        )
        res = run_support_stage(
            self.db,
            cfg,
            omp,
            item,
            repo_dir=self.repo,
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
            is_paused=lambda: False,
        )
        self.assertEqual(omp.run_stage.call_count, 3)
        runs = self.db.list_stage_runs(item_id=item.id)
        self.assertEqual([run.status for run in runs], ["failed"])
        # Exhaustion routes to the resolver instead of an owner card or a park.
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.BLOCKED)
        self.assertEqual(len(self.db.list_gates(item_id=item.id)), 1)
        self.assertTrue(res.ok)

    def test_support_stage_rejects_a_production_item(self) -> None:
        cfg = _cfg(self.tmp)
        item = self.db.create_item(
            kind=ItemKind.MODEL, title="Production", stage=Stage.FIT_ASSESSMENT
        )
        item = self.db.transition_item(item.id, to_status=ItemStatus.RUNNING)
        omp = mock.Mock()
        with self.assertRaises(SupportStageError):
            run_support_stage(
                self.db,
                cfg,
                omp,
                item,
                repo_dir=self.repo,
                receipts_root=self.tmp / "state" / "receipts",
                transcript_dir=self.tmp / "state" / "sessions" / "support",
            )


if __name__ == "__main__":
    unittest.main()


class FactoryStateContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _cfg(self, host: str, port: int):
        cfg = _cfg(self.tmp)
        cfg.app.server = SimpleNamespace(host=host, port=port)
        return cfg

    def _item(self, index: int = 0):
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title=f"Factory state {index}",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
        )
        return self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )

    def _add_spend(self, item, stage: Stage, n: int, cost_usd: float):
        """One finished stage run that spent money in the item's episode."""
        run = self.db.create_stage_run(
            item_id=item.id, stage=stage, attempt=n, runner_kind=RunnerKind.OMP
        )
        return self.db.finish_stage_run(run.id, status="failed", cost_usd=cost_usd)

    def _add_run(self, item, n: int, *, error_detail: str = "", output=None):
        run = self.db.create_stage_run(
            item_id=item.id, stage=Stage.AUTHORING, attempt=n, runner_kind=RunnerKind.OMP
        )
        self.db.finish_stage_run(
            run.id,
            status="failed",
            error_detail=error_detail,
            output=output if output is not None else {"ok": True},
        )
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE stage_runs SET started_at = ? WHERE id = ?",
                (f"2026-12-01T00:00:{n:02d}Z", run.id),
            )
        return run

    def test_recent_runs_is_newest_first_and_bounded(self) -> None:
        from autofactory.pipeline.support import _recent_runs

        item = self._item()
        runs = [
            self._add_run(
                item,
                n,
                error_detail="e" * 2000 if n == 10 else "boom",
                output={"text": "o" * 2000} if n == 10 else {"ok": True},
            )
            for n in range(1, 11)
        ]
        block = _recent_runs(self.db, item.id, exclude_run_id=None)
        self.assertEqual(block["total"], 10)
        self.assertEqual(block["count"], 8)
        self.assertTrue(block["truncated"])
        self.assertEqual(block["runs"][0]["id"], runs[-1].id)
        self.assertEqual(block["runs"][-1]["id"], runs[2].id)
        self.assertNotEqual(block["runs"][0]["id"], runs[0].id)
        for entry in block["runs"]:
            self.assertLessEqual(len(entry["error_detail"]), 400)
            self.assertLessEqual(len(entry["output_excerpt"]), 800)
        self.assertTrue(block["runs"][0]["error_detail"].endswith("..."))
        self.assertTrue(block["runs"][0]["output_excerpt"].endswith("..."))
        self.assertLessEqual(len(json.dumps(block)), 6000)

    def test_recent_runs_drops_oldest_runs_to_fit_the_char_cap(self) -> None:
        from autofactory.pipeline.support import _recent_runs

        item = self._item(1)
        for n in range(1, 9):
            self._add_run(item, n, error_detail="e" * 2000, output={"text": "o" * 2000})
        block = _recent_runs(self.db, item.id, exclude_run_id=None)
        self.assertLessEqual(len(json.dumps(block)), 6000)
        self.assertLess(block["count"], 8)
        self.assertEqual(block["total"], 8)
        self.assertTrue(block["truncated"])

    def test_factory_api_url_maps_wildcard_bind_to_loopback(self) -> None:
        from autofactory.pipeline.support import _factory_api_url

        self.assertEqual(_factory_api_url(self._cfg("198.51.100.30", 9100)), "http://198.51.100.30:9100")
        self.assertEqual(_factory_api_url(self._cfg("0.0.0.0", 9100)), "http://127.0.0.1:9100")
        self.assertEqual(_factory_api_url(self._cfg("::", 9100)), "http://127.0.0.1:9100")

    def test_prompts_use_the_placeholder_and_run_stage_substitutes_it(self) -> None:
        from autofactory.omp_runner import PROMPTS_DIR

        for name in ("support-verifying", "support-authoring", "support-backlog", "troubleshooting"):
            text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
            self.assertIn("{factory.api_url}", text, name)
            self.assertNotIn("8420", text, name)

        anchors = {
            "support-verifying": "## Output",
            "troubleshooting": "## Output",
            "support-authoring": "## Routine maintenance",
            "support-backlog": "## Work budget",
        }
        for name, anchor in anchors.items():
            text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
            self.assertLess(text.index("## Factory state"), text.index(anchor), name)

        for name in ("support-backlog", "troubleshooting"):
            text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
            self.assertIn("factory.db?q=SELECT", text, name)
            self.assertNotIn(":stage_runs?q=", text, name)

        prompts = self.tmp / "prompts"
        prompts.mkdir()
        (prompts / "troubleshooting.md").write_text(
            "Factory: {factory.api_url}\n", encoding="utf-8"
        )
        captured: dict[str, str] = {}

        def fake_pump(
            self_, cmd, cwd, transcript_handle, on_output, max_time_s, run_id, prompt_text, pid_path=None
        ):
            captured["prompt_text"] = prompt_text
            return None, [], False

        omp = OmpRunner(omp_bin=str(self.tmp / "omp"))
        with (
            mock.patch("autofactory.omp_runner.PROMPTS_DIR", prompts),
            mock.patch.object(OmpRunner, "_pump", fake_pump),
        ):
            omp.run_stage(
                "troubleshooting",
                context_block="{}",
                cwd=self.tmp,
                transcript_dir=self.tmp / "sessions",
                run_id="triage-test",
                prompt_vars={"factory.api_url": "http://127.0.0.1:9100"},
            )
        self.assertIn("http://127.0.0.1:9100", captured["prompt_text"])
        self.assertNotIn("{factory.api_url}", captured["prompt_text"])


class SupportLandingTruthTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.db = FactoryDB(self.tmp / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _payload(self) -> dict:
        return {
            "verdict": "pass",
            "checks": [{"name": "gate", "result": "pass", "evidence": "green"}],
            "reason": "verification passed",
        }

    def test_published_support_verification_waits_for_merge(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Published support change",
            item_id="support-published",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
            status=ItemStatus.RUNNING,
            pr_url="https://github.com/example/repo/pull/77",
            pr_branch="autofactory/support-published",
            spec={
                "support": {
                    "artifacts": {
                        "commit_sha": "a" * 40,
                        "pr_url": "https://github.com/example/repo/pull/77",
                    }
                }
            },
            actor="test",
        )
        result = _apply_verifying(
            self.db, item, self._payload(), None, actor="test", cfg=None
        )
        self.assertTrue(result.ok, result.error)
        updated = self.db.get_item(item.id)
        assert updated is not None
        self.assertIs(updated.stage, Stage.VERIFYING)
        self.assertIs(updated.status, ItemStatus.AWAITING_MERGE)
        self.assertEqual(updated.shipped_at, "")
        landing = updated.spec["landing"]
        self.assertEqual(landing["state"], "awaiting_merge")
        self.assertEqual(landing["pr_number"], 77)
        self.assertEqual(landing["branch"], "autofactory/support-published")
        self.assertEqual(landing["head_sha"], "a" * 40)
        self.assertEqual(landing["source"], "support")

    def test_support_repair_pass_records_completion_and_resets_wait(self) -> None:
        job = self.db.create_item(
            kind=ItemKind.MERGE_PR,
            title="Merge PR #88",
            item_id="item-merge-pr-88",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
            pr_url="https://github.com/example/repo/pull/88",
            spec={
                "merge": {
                    "pr_number": 88,
                    "pr_url": "https://github.com/example/repo/pull/88",
                    "state": "blocked",
                    "blocked_at": "2026-12-20T00:00:00Z",
                    "wait_started_at": "2026-12-20T00:00:00Z",
                }
            },
            actor="test",
        )
        repair = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Fix PR #88",
            item_id="item-merge-fix-pr-88",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
            status=ItemStatus.RUNNING,
            pr_url="https://github.com/example/repo/pull/88",
            pr_branch="autofactory/owner-88",
            spec={
                "merge_fix": {
                    "pr_number": 88,
                    "head_branch": "autofactory/owner-88",
                    "head_sha": "a" * 40,
                    "block_seq": 1,
                },
                "support": {
                    "artifacts": {
                        "commit_sha": "b" * 40,
                        "pr_url": "https://github.com/example/repo/pull/88",
                    }
                },
            },
            actor="test",
        )
        evidence = {
            "old_head": "a" * 40,
            "new_head": "b" * 40,
            "check_verdict": "green",
        }
        with mock.patch(
            "autofactory.pipeline.support.repair_supersession", return_value=None
        ), mock.patch(
            "autofactory.pipeline.support.repair_effectiveness",
            return_value=(True, "repair_effective", evidence),
        ):
            result = _apply_verifying(
                self.db, repair, self._payload(), None, actor="test", cfg=None
            )
        self.assertTrue(result.ok, result.error)
        updated = self.db.get_item(repair.id)
        assert updated is not None
        self.assertIs(updated.status, ItemStatus.AWAITING_MERGE)
        self.assertEqual(updated.shipped_at, "")
        self.assertTrue(updated.spec["merge_fix"]["effective"])
        self.assertTrue(updated.spec["merge_fix"]["completed_at"])
        self.assertEqual(updated.spec["landing"]["state"], "awaiting_merge")
        refreshed_job = self.db.get_item(job.id)
        assert refreshed_job is not None
        merge = refreshed_job.spec["merge"]
        self.assertNotEqual(merge["wait_started_at"], "2026-12-20T00:00:00Z")
        self.assertTrue(merge.get("last_repair_done_at"))
        self.assertTrue(merge.get("last_repair_effective"))
        events = self.db.list_recent_events(
            entity_type="pr",
            entity_id="88",
            event_type="pr.repair_completed",
            limit=10,
        )
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0].payload["effective"])
        self.assertEqual(events[0].payload["repair_item_id"], repair.id)

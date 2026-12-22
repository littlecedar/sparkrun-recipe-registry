"""Resolver case lifecycle: candidates, iteration loop, review, apply, budgets."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from autofactory import gates, health, resolver
from autofactory.autonomy import AutonomyStore
from autofactory.config import (
    GitHubConfig,
    OmpConfig,
    OmpStageBudget,
    PathsConfig,
    ResolverConfig,
    SchedulerConfig,
    SparkrunConfig,
)
from autofactory.db import FactoryDB
from autofactory.models import (
    GateStatus,
    GateType,
    ItemKind,
    ItemSource,
    ItemStatus,
    Stage,
    Track,
)
from autofactory.omp_runner import OmpRunResult
from autofactory.webdjango import cards

DIFF = (
    "diff --git a/f.txt b/f.txt\n"
    "index 7898192..6178079 100644\n"
    "--- a/f.txt\n"
    "+++ b/f.txt\n"
    "@@ -1 +1 @@\n"
    "-a\n"
    "+b\n"
)
SHA = hashlib.sha256(DIFF.encode("utf-8")).hexdigest()


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {proc.stderr}")
    return proc.stdout.strip()


def _make_repo(root: Path) -> tuple[Path, Path, str]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "f.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-m", "base")
    bare = root / "origin.git"
    _git(root, "init", "--bare", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    return repo, bare, _git(repo, "rev-parse", "HEAD")


def _make_gh(root: Path, number: int = 42) -> Path:
    path = root / "gh"
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "pr" ] && [ "$2" = "view" ]; then exit 1; fi\n'
        'if [ "$1" = "pr" ] && [ "$2" = "create" ]; then\n'
        f'  echo "https://example.test/pull/{number}"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _cfg(root: Path, *, gh: Path | None = None, **resolver_kwargs) -> SimpleNamespace:
    state = root / "state"
    paths = PathsConfig(repo_dir=root / "repo", state_dir=state)
    app = SimpleNamespace(
        paths=paths,
        omp=OmpConfig(
            binary="omp",
            default_model="@task",
            stages={
                "resolver": OmpStageBudget(model="@task", max_cost_usd=2.0, max_time_s=2400),
                "resolver_review": OmpStageBudget(
                    model="@plan", max_cost_usd=2.0, max_time_s=2400
                ),
            },
        ),
        scheduler=SchedulerConfig(),
        sparkrun=SparkrunConfig(binary="sparkrun", home_override=None),
        github=GitHubConfig(gh_binary=str(gh or root / "gh")),
        resolver=ResolverConfig(**resolver_kwargs),
    )
    return SimpleNamespace(app=app, fleet=None)


class FakeOmp:
    """Scripted resolver/reviewer turns; records every budget it was given."""

    def __init__(
        self,
        resolvers: list[dict],
        reviews: list[dict],
        *,
        resolver_model: str = "@run/resolver",
        review_model: str = "@run/reviewer",
        review_session: str | None = None,
    ) -> None:
        self.resolvers = list(resolvers)
        self.reviews = list(reviews)
        self.resolver_model = resolver_model
        self.review_model = review_model
        self.review_session = review_session
        self.resolver_calls: list[dict] = []
        self.review_calls: list[dict] = []

    def transcript_path(self, stage: str, run_id: str, directory: Path) -> Path:
        return Path(directory) / f"omp-{stage}-{run_id}.jsonl"

    def _answer(self, queue: list[dict], record: list[dict], stage: str, **kwargs):
        record.append(
            {
                "context": kwargs.get("context_block") or "",
                "max_cost_usd": kwargs.get("max_cost_usd"),
                "max_time_s": kwargs.get("max_time_s"),
                "run_id": kwargs.get("run_id"),
            }
        )
        run_id = str(kwargs.get("run_id") or "x")
        transcript = self.transcript_path(
            stage, run_id, Path(kwargs.get("transcript_dir") or ".")
        )
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(f"# {stage} turn {run_id}\n", encoding="utf-8")
        session_id = (
            self.review_session
            if stage != "resolver" and self.review_session is not None
            else run_id
        )
        payload = queue.pop(0) if queue else {"insufficient_evidence": True, "reason": "no script"}
        if isinstance(payload, dict) and "_error" in payload:
            return OmpRunResult(
                ok=False,
                stage=stage,
                returncode=payload.get("_returncode"),
                error_class=str(payload["_error"]),
                error_detail=str(payload.get("_detail") or payload["_error"]),
                cost_usd=float(payload.get("_cost") or 0.0),
                session_id=session_id,
                transcript_path=str(transcript),
            )
        return OmpRunResult(
            ok=True,
            stage=stage,
            returncode=0,
            payload=payload,
            cost_usd=0.5,
            tokens_in=10,
            tokens_out=5,
            model=self.resolver_model if stage == "resolver" else self.review_model,
            session_id=session_id,
            transcript_path=str(transcript),
        )

    def run_stage(self, stage: str, **kwargs):
        if stage == "resolver":
            return self._answer(self.resolvers, self.resolver_calls, stage, **kwargs)
        return self._answer(self.reviews, self.review_calls, stage, **kwargs)


class _PausingOmp(FakeOmp):
    """Flips a shared pause flag once the resolver turn has returned."""

    def __init__(self, resolvers: list[dict], reviews: list[dict], state: dict) -> None:
        super().__init__(resolvers, reviews)
        self.state = state

    def run_stage(self, stage: str, **kwargs):
        result = super().run_stage(stage, **kwargs)
        if stage == "resolver":
            self.state["paused"] = True
        return result


class _StepBudgetStore:
    """Per-step ceilings keyed by stage, as the live budget store resolves them."""

    def __init__(self, **rows: tuple[float, int]) -> None:
        self.rows = rows

    def resolve_step(self, stage: str) -> dict[str, dict]:
        # Unlisted steps resolve to nothing, as a real store's empty rows do; the
        # case's explicit spec.budget is what the pair is actually bounded by.
        cost, seconds = self.rows.get(stage, (0.0, 0))
        return {
            "max_cost_usd": {"value": cost, "source": f"step:{stage}"},
            "max_time_s": {"value": seconds, "source": f"step:{stage}"},
        }


def no_fix_payload(base_sha: str, key: str, reason: str) -> dict:
    return {
        "recommendation": "no_fix",
        "reason": reason,
        "base_sha": base_sha,
        "anomaly_key": key,
    }


def no_fix_review_payload(*, verdict: str = "no_fix", reason: str = "") -> dict:
    return {
        "verdict": verdict,
        "diagnosis": "the blocked work is obsolete",
        "reason": reason or "no change inside this repository clears it",
        "disagreements": [] if verdict == "no_fix" else ["the work is still wanted"],
        "inspected": ["f.txt"],
        "model": "@plan",
    }


def resolver_payload(base_sha: str, key: str, *, diff: str = DIFF, verification=None) -> dict:
    return {
        "insufficient_evidence": False,
        "symptom": "f.txt says a",
        "root_cause": "f.txt was never flipped to b",
        "existing_paths_failed": "retry and reassess both reuse the same value",
        "blast_radius": "one test fixture",
        "rollback": "git revert the commit",
        "not_fixed": [],
        "verification": verification or [{"command": "grep -q b f.txt", "exit_code": 0}],
        "diff": diff,
        "base_sha": base_sha,
        "anomaly_key": key,
    }


def review_payload(*, verdict: str = "disagree", inspected=None, sha: str = SHA) -> dict:
    agree = verdict == "agree"
    return {
        "verdict": verdict,
        "diagnosis": "the change flips the fixture",
        "diff_entails_diagnosis": agree,
        "root_cause_supported": agree,
        "verification_falsifies": agree,
        "rollback_executable": agree,
        "not_fixed_honest": agree,
        "verification": "grep -q b f.txt exits 0",
        "falsifier_tested": "the old value still returns",
        "reason": "independent review",
        "disagreements": [] if agree else ["the diff does not test the alternative"],
        "inspected": inspected or ["f.txt"],
        "changeset_sha": sha,
        "model": "@plan",
    }


class ResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.repo, self.bare, self.base = _make_repo(self.root)
        self.gh = _make_gh(self.root)
        self.cfg = _cfg(self.root, gh=self.gh)
        self.db = FactoryDB(self.root / "state" / "factory.db")
        self.db.initialize()
        self.transcripts = Path(self.cfg.app.paths.sessions_dir)
        self.transcripts.mkdir(parents=True, exist_ok=True)
        patcher = mock.patch(
            "autofactory.resolver.identity.code_identity", return_value=self.base
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        clear = mock.patch("autofactory.resolver._anomaly_clear", return_value=False)
        clear.start()
        self.addCleanup(clear.stop)

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_resolver_candidates_from_all_four_triggers(self) -> None:
        tier_item = self._affected()
        from autofactory import gates as gates_mod

        # A legacy tier-3 technical card: no new code path opens one, but the
        # resolver still has to recognise the rows already on disk.
        self.db.open_gate(
            tier_item.id,
            GateType.FAILURE_TRIAGE,
            "technical escalation",
            details={
                "support_class": "technical",
                "agent_handling": {"state": "escalated", "tier": 3},
                "agent_reason": "exhausted",
                "question": "Retry or retire?",
            },
            actor="test",
        )
        stuck = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Stuck",
            track=Track.SUPPORT,
            stage=Stage.RESEARCHING,
            status=ItemStatus.BLOCKED,
            actor="test",
        )
        repeat_item = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Repeat",
            stage=Stage.PRE_PRODUCTION,
            actor="test",
        )
        for idx in range(3):
            run = self.db.create_stage_run(
                item_id=repeat_item.id,
                stage=Stage.PRE_PRODUCTION,
                attempt=idx + 1,
                runner_kind="omp",
                run_id=f"repeat-{idx}",
                actor="test",
            )
            self.db.finish_stage_run(
                run.id,
                status="failed",
                error_class="ValueError",
                error_detail="boom",
                actor="test",
            )
        self.db.update_item(repeat_item.id, last_error_sig="boom", actor="test")
        systemic = []
        for idx in range(2):
            item = self.db.create_item(
                kind=ItemKind.MAINTENANCE,
                title=f"Systemic {idx}",
                stage=Stage.PRE_PRODUCTION,
                actor="test",
            )
            run = self.db.create_stage_run(
                item_id=item.id,
                stage=Stage.PRE_PRODUCTION,
                attempt=1,
                runner_kind="omp",
                run_id=f"sys-{idx}",
                actor="test",
            )
            self.db.finish_stage_run(
                run.id, status="failed", error_class="Timeout", error_detail="timed out", actor="test"
            )
            systemic.append(item)
        candidates = health.resolver_candidates(
            self.db, now=time.time(), grace_s=0, stuck_s=0, repeat_n=3
        )
        kinds = {candidate["kind"] for candidate in candidates}
        self.assertEqual(kinds, {"tier3", "stuck", "repeat", "systemic"})
        keys = {candidate["key"] for candidate in candidates}
        self.assertIn(f"tier3:{tier_item.id}", next(iter(k for k in keys if k.startswith("tier3"))))
        self.assertIn(f"stuck:{stuck.id}:researching", keys)
        self.assertEqual(
            len([c for c in candidates if c["kind"] == "systemic"]), 1
        )

    def _affected(self) -> object:
        return self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Affected work",
            model_repo="org/model",
            stage=Stage.FIT_ASSESSMENT,
            actor="test",
        )

    def _candidate(self, item, key: str = "sig:backlog:ValueError:boom") -> dict:
        return {
            "key": key,
            "family": "backlog:ValueError",
            "kind": "repeat",
            "item_id": item.id,
            "gate_id": "",
            "evidence": {"summary": "three identical failures"},
        }

    def _case(self, *, key: str = "sig:backlog:ValueError:boom"):
        item = self._affected()
        case_item = resolver.ensure_case(
            self.db, self._candidate(item, key), repo_dir=self.cfg.app.paths.repo_dir, actor="test"
        )
        assert case_item is not None
        return item, case_item

    # 1. A disagreement never escalates; the pair continues the same conversation.
    def test_disagreement_iterates_with_the_conversation(self) -> None:
        affected, case_item = self._case()
        omp = FakeOmp(
            [resolver_payload(self.base, case_item.spec["resolver_case"]["key"])] * 3,
            [review_payload(verdict="disagree")] * 3,
        )
        for _ in range(3):
            result = resolver.run_case_turn(
                self.db,
                self.cfg,
                omp,
                self.db.get_item(case_item.id),
                repo_dir=self.repo,
                transcript_dir=self.transcripts,
                actor="support",
            )
            self.assertTrue(result.ok)
        case = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertEqual(case["state"], "iterating")
        self.assertEqual(len(case["iterations"]), 3)
        self.assertEqual([c["max_cost_usd"] for c in omp.resolver_calls], [5.0, 5.0, 5.0])
        self.assertEqual([c["max_time_s"] for c in omp.resolver_calls], [14400, 14400, 14400])
        self.assertIn("does not test the alternative", omp.resolver_calls[1]["context"])
        third = omp.resolver_calls[2]["context"]
        self.assertIn('"n": 2', third)
        self.assertIn("does not test the alternative", third)
        self.assertNotEqual(third, omp.resolver_calls[0]["context"])
        context = omp.resolver_calls[0]["context"]
        self.assertIn("$5.00 and 4h per turn", context)
        self.assertNotIn("turns allowed", context)
        self.assertIn("Do not inspect autofactory/resolver.py", context)
        self.assertIn(f"\"affected_item\": \"{affected.id}\"", context)
        self.assertFalse(self.db.list_gates(item_id=affected.id))
        self.assertFalse(self.db.list_gates(item_id=case_item.id))
        self.assertEqual(self.db.list_items(kind=ItemKind.MERGE_PR), [])
        self.assertEqual(self.db.get_item(case_item.id).pr_url, "")
        # The conversation is the record: two ordered rows per exchange.
        rows = resolver._conversation_rows(Path(case["conversation_path"]))
        self.assertEqual([row["role"] for row in rows], ["resolver", "reviewer"] * 3)
        self.assertEqual([row["attempt"] for row in rows], [1, 1, 2, 2, 3, 3])
        self.assertEqual([row["n"] for row in rows], [1, 2, 3, 4, 5, 6])
        self.assertEqual(rows[0]["changeset"]["sha256"], rows[1]["changeset"]["sha256"])
        self.assertEqual(rows[1]["verdict"], "disagree")

    def test_resolver_turn_stages_and_runs_the_db_tool_for_both_roles(self) -> None:
        affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        probes: list[dict] = []

        class ProbeOmp(FakeOmp):
            def run_stage(self, stage, **kwargs):
                if stage in ("resolver", "resolver_review"):
                    cwd = Path(kwargs["cwd"])
                    tool = cwd / ".resolver" / "bin" / "resolver-db"
                    request_name = (
                        "turn-request.json" if stage == "resolver" else "review-request.json"
                    )
                    request = json.loads(
                        (cwd / ".resolver" / request_name).read_text(encoding="utf-8")
                    )
                    proc = subprocess.run(
                        [sys.executable, str(tool), "item", affected.id],
                        cwd=str(cwd),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    probes.append(
                        {
                            "stage": stage,
                            "exists": tool.is_file(),
                            "executable": os.access(tool, os.X_OK),
                            "request_tool": request.get("db_tool"),
                            "rc": proc.returncode,
                            "stdout": proc.stdout,
                            "stderr": proc.stderr,
                        }
                    )
                return super().run_stage(stage, **kwargs)

        omp = ProbeOmp(
            [resolver_payload(self.base, key)],
            [review_payload(verdict="agree")],
        )
        result = resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        self.assertTrue(result.ok)
        self.assertEqual(
            [probe["stage"] for probe in probes], ["resolver", "resolver_review"]
        )
        for probe in probes:
            self.assertTrue(probe["exists"], probe)
            self.assertTrue(probe["executable"], probe)
            self.assertEqual(probe["request_tool"], ".resolver/bin/resolver-db")
            self.assertEqual(probe["rc"], 0, probe["stderr"])
            payload = json.loads(probe["stdout"])
            self.assertEqual(payload["item"]["id"], affected.id)

    def test_resolver_and_reviewer_prompts_name_the_db_tool(self) -> None:
        from autofactory.omp_runner import load_stage_prompt

        resolver_prompt = load_stage_prompt("resolver")
        self.assertIn(".resolver/bin/resolver-db", resolver_prompt)
        self.assertIn("No network, fleet, docker or database writes", resolver_prompt)
        review_prompt = load_stage_prompt("resolver_review")
        self.assertIn(".resolver/bin/resolver-db", review_prompt)
        self.assertIn("db-snapshot.db", review_prompt)

    def test_turn_ceiling_exhaustion_retires_with_recorded_verdict(self) -> None:
        affected, case_item = self._case()
        omp = FakeOmp(
            [{"_error": "budget_exceeded", "_returncode": 3}],
            [],
        )
        result = resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        self.assertTrue(result.ok)
        saved = self.db.get_item(case_item.id)
        self.assertEqual(saved.stage, Stage.RETIRED)
        case = resolver.case_spec(saved)
        self.assertEqual(case["state"], "turn_ceiling_exhausted")
        self.assertEqual(case["outcome"], "turn_ceiling_exhausted:money")
        self.assertEqual(case["verdict"], "turn_ceiling_exhausted:money")
        self.assertFalse(self.db.list_gates(item_id=affected.id))
        stopped = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=case_item.id)
            if event.event_type == "resolver.stopped"
        ]
        self.assertEqual(len(stopped), 1)
        self.assertEqual(stopped[0].payload["action"], "retired_with_verdict")
        self.assertEqual(stopped[0].payload["verdict"], "turn_ceiling_exhausted:money")
        # The overrun retires; it never bounces the case back to the queue.
        requeued = [
            event
            for event in self.db.list_events(
                entity_type="item", entity_id=case_item.id, limit=500
            )
            if event.event_type == "item.transitioned"
            and "next turn queued" in str((event.payload or {}).get("reason") or "")
        ]
        self.assertEqual(requeued, [])

    def test_non_budget_turn_failure_iterates_without_a_card(self) -> None:
        affected, case_item = self._case()
        omp = FakeOmp(
            [
                {"_error": "schema_error", "_returncode": 1},
                {"insufficient_evidence": True, "reason": "still gathering"},
            ],
            [],
        )
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        first = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertEqual(first["state"], "iterating")
        self.assertEqual(len(first["iterations"]), 1)
        self.assertNotIn("turn_allowance", first)
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        case = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertEqual(case["state"], "iterating")
        self.assertEqual(len(case["iterations"]), 2)
        self.assertFalse(self.db.list_gates(item_id=affected.id))
        self.assertFalse(self.db.list_gates(item_id=case_item.id))

    def test_reviewer_turn_ceiling_escalates(self) -> None:
        affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        omp = FakeOmp(
            [resolver_payload(self.base, key)],
            [{"_error": "timeout", "_returncode": 124}],
        )
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        case = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertEqual(case["state"], "turn_ceiling_exhausted")
        self.assertEqual(case["outcome"], "turn_ceiling_exhausted:time")
        self.assertEqual(case["verdict"], "turn_ceiling_exhausted:time")
        self.assertFalse(self.db.list_gates(item_id=affected.id))

    def test_review_run_records_the_transcript_the_runner_wrote(self) -> None:
        affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        # A schema rejection runs attempt 2, so the row must follow the retry.
        omp = FakeOmp(
            [resolver_payload(self.base, key)],
            [review_payload(verdict="maybe"), review_payload(verdict="agree")],
        )
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        run = self.db.get_stage_run(f"{case_item.id}-review-i1")
        assert run is not None
        review_run_id = omp.review_calls[-1]["run_id"]
        written = omp.transcript_path("resolver_review", review_run_id, self.transcripts)
        self.assertEqual(run.log_path, str(written))
        self.assertEqual(
            Path(run.log_path).read_text(encoding="utf-8"),
            f"# resolver_review turn {review_run_id}\n",
        )

    def test_review_turn_uses_the_review_step_ceiling(self) -> None:
        affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        omp = FakeOmp([resolver_payload(self.base, key)], [review_payload(verdict="agree")])
        omp.budget_store = _StepBudgetStore(
            resolver=(5.0, 14400), resolver_review=(2.0, 3600)
        )
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        self.assertEqual(
            (omp.resolver_calls[0]["max_cost_usd"], omp.resolver_calls[0]["max_time_s"]),
            (5.0, 14400),
        )
        self.assertEqual(
            (omp.review_calls[0]["max_cost_usd"], omp.review_calls[0]["max_time_s"]),
            (2.0, 3600),
        )
        self.assertIn("$2.00 and 1h per turn", omp.review_calls[0]["context"])

    def test_finish_iteration_survives_a_mid_turn_version_bump(self) -> None:
        affected, case_item = self._case()
        self.db.transition_item(
            case_item.id,
            to_status=ItemStatus.RUNNING,
            actor="test",
        )
        stale = self.db.get_item(case_item.id)
        resolver._save(self.db, stale, resolver.case_spec(stale), actor="test")
        saved = resolver._finish_iteration(
            self.db,
            stale,
            resolver.case_spec(self.db.get_item(stale.id)),
            actor="test",
            resolver_outcome="resolver_failed",
            detail="schema_error",
        )
        self.assertEqual(len(resolver.case_spec(saved)["iterations"]), 1)
        self.assertEqual(saved.status, ItemStatus.QUEUED)

    def test_sweep_recovers_a_dropped_result(self) -> None:
        affected, case_item = self._case()
        self.db.transition_item(
            case_item.id,
            to_status=ItemStatus.RUNNING,
            actor="test",
        )
        run = self.db.create_stage_run(
            item_id=case_item.id,
            stage=Stage.BACKLOG,
            attempt=1,
            runner_kind="omp",
            run_id="dropped-turn",
            actor="test",
        )
        self.db.finish_stage_run(
            run.id,
            status="failed",
            error_class="schema_error",
            error_detail="the turn ended without the stage JSON",
            actor="test",
        )
        report = resolver.sweep(self.db, self.cfg, {})
        saved = self.db.get_item(case_item.id)
        self.assertEqual(saved.status, ItemStatus.QUEUED)
        case = resolver.case_spec(saved)
        self.assertEqual(case["state"], "iterating")
        self.assertEqual(len(case["iterations"]), 1)
        self.assertEqual(case["iterations"][0]["resolver_outcome"], "schema_error")
        self.assertNotIn("turn_allowance", case)
        self.assertIn(case_item.id, report["requeued"])
        self.assertFalse(self.db.list_gates(item_id=affected.id))

    def test_cleared_anomaly_closes_without_a_turn_or_gate(self) -> None:
        affected, case_item = self._case()
        omp = FakeOmp([], [])
        with mock.patch("autofactory.resolver._anomaly_clear", return_value=True):
            result = resolver.run_case_turn(
                self.db,
                self.cfg,
                omp,
                self.db.get_item(case_item.id),
                repo_dir=self.repo,
                transcript_dir=self.transcripts,
                actor="support",
            )
        self.assertTrue(result.ok)
        self.assertEqual(omp.resolver_calls, [])
        saved = self.db.get_item(case_item.id)
        self.assertEqual(saved.stage, Stage.RETIRED)
        case = resolver.case_spec(saved)
        self.assertEqual(case["state"], "resolved")
        self.assertEqual(case["outcome"], "anomaly_cleared")
        self.assertFalse(self.db.list_gates(item_id=affected.id))

    def test_pause_refuses_the_review_run_and_requeues_the_case(self) -> None:
        affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        state = {"paused": False}
        identity = {
            "actor": "deploy-281-r2",
            "reason": "deploy to 51a4c6cb",
            "at": "2026-01-01T00:00:00Z",
            "source": "deploy",
        }
        omp = _PausingOmp([resolver_payload(self.base, key)], [review_payload()], state)
        # Dispatch has already claimed the item; only _finish_iteration can
        # put it back on the queue, so this proves the requeue.
        self.db.transition_item(
            case_item.id, to_status=ItemStatus.RUNNING, actor="test"
        )
        result = resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
            is_paused=lambda: state["paused"],
            pause_identity=lambda: dict(identity),
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.exec_status, "paused")
        self.assertEqual(len(omp.resolver_calls), 1)
        self.assertEqual(omp.review_calls, [])
        run = self.db.get_stage_run(f"{case_item.id}-review-i1")
        self.assertIsNotNone(run)
        self.assertEqual(run.status, "paused")
        self.assertTrue(run.output["refused"])
        self.assertEqual(run.output["pause"], identity)
        saved = self.db.get_item(case_item.id)
        self.assertEqual(saved.status, ItemStatus.QUEUED)
        case = resolver.case_spec(saved)
        self.assertEqual(case["state"], "iterating")
        self.assertEqual(len(case["iterations"]), 1)
        self.assertEqual(case["iterations"][0]["resolver_outcome"], "paused")
        self.assertFalse(self.db.list_gates(item_id=case_item.id))
        self.assertFalse(self.db.list_gates(item_id=affected.id))
        with self.db.transaction() as conn:
            live = conn.execute(
                "select count(*) from stage_runs where started_at is not null "
                "and julianday(started_at) > julianday(?) "
                "and status in ('running', 'triage', 'interrupted')",
                (identity["at"],),
            ).fetchone()[0]
        self.assertEqual(live, 0)

    def test_resume_after_a_refused_review_dispatches_fresh_run_ids(self) -> None:
        affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        state = {"paused": False}
        identity = {
            "actor": "deploy-281-r2",
            "reason": "deploy to 51a4c6cb",
            "at": "2026-01-01T00:00:00Z",
            "source": "deploy",
        }
        omp = _PausingOmp([resolver_payload(self.base, key)], [], state)
        first = resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
            is_paused=lambda: state["paused"],
            pause_identity=lambda: dict(identity),
        )
        self.assertEqual(first.exec_status, "paused")
        self.assertEqual(omp.review_calls, [])

        state["paused"] = False
        resumed = FakeOmp(
            [resolver_payload(self.base, key)], [review_payload(verdict="disagree")]
        )
        self.db.transition_item(
            case_item.id, to_status=ItemStatus.RUNNING, actor="test"
        )
        second = resolver.run_case_turn(
            self.db,
            self.cfg,
            resumed,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
            is_paused=lambda: state["paused"],
            pause_identity=lambda: dict(identity),
        )
        self.assertTrue(second.ok)
        self.assertIsNotNone(self.db.get_stage_run(f"{case_item.id}-i2"))
        self.assertIsNotNone(self.db.get_stage_run(f"{case_item.id}-review-i2"))
        case = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertEqual(len(case["iterations"]), 2)
        self.assertEqual(case["iterations"][1]["n"], 2)
        # Negative control: an unpaused dispatch still spawns the reviewer.
        self.assertEqual(len(resumed.review_calls), 1)
        self.assertEqual(resumed.review_calls[0]["run_id"], f"{case_item.id}-review-2-a1")
        self.assertFalse(self.db.list_gates(item_id=affected.id))

    def _prepared_case(self, *, verification=None, diff: str = DIFF):
        affected, case_item = self._case()
        case = resolver.case_spec(case_item)
        patch_dir = Path(self.cfg.app.paths.state_dir) / "resolver" / case_item.id / "iter-1"
        patch_dir.mkdir(parents=True)
        patch = patch_dir / "changeset.patch"
        patch.write_text(diff, encoding="utf-8")
        case.update(
            {
                "state": "approved",
                "changeset": {
                    "path": str(patch),
                    "sha256": hashlib.sha256(diff.encode()).hexdigest(),
                    "files": ["f.txt"],
                    "stat": "1 file",
                },
                "verification": verification
                or [{"command": "grep -q b f.txt", "exit_code": 0}],
                "root_cause": "fixture",
                "rollback": "revert",
            }
        )
        saved = resolver._save(self.db, case_item, case, actor="test")
        return affected, saved, patch

    # 3. A verification mismatch iterates and pushes nothing.
    def test_apply_failure_iterates_and_pushes_nothing(self) -> None:
        affected, case_item, _patch = self._prepared_case(
            verification=[{"command": "exit 3", "exit_code": 0}]
        )
        saved = resolver.apply_case(self.db, self.cfg, case_item, actor="test")
        case = resolver.case_spec(self.db.get_item(saved.id))
        self.assertEqual(case["state"], "iterating")
        self.assertIn("verification mismatch", case["nudge"])
        self.assertEqual(self.db.get_item(saved.id).pr_url, "")
        self.assertEqual(self.db.list_items(kind=ItemKind.MERGE_PR), [])
        branches = _git(self.bare, "branch", "--list")
        self.assertNotIn("autofactory/", branches)

    def test_apply_composes_a_six_section_pr_body(self) -> None:
        affected, case_item, _patch = self._prepared_case()
        published = SimpleNamespace(
            branch=f"autofactory/{case_item.id}",
            commit_sha="0" * 40,
            pr_url="https://github.com/example/repo/pull/7",
            created=True,
            title="Resolver",
        )
        with mock.patch(
            "autofactory.workspace.IsolatedWorkspace.open_or_update_pr",
            return_value=published,
        ) as opener:
            saved = resolver.apply_case(self.db, self.cfg, case_item, actor="test")
        self.assertEqual(resolver.case_spec(saved)["state"], "applied")
        body = opener.call_args.kwargs["body"]
        for heading in (
            "## What and why",
            "## Mechanism",
            "## Verification",
            "## Risk and rollback",
            "## Not covered",
            "## Checklist",
        ):
            self.assertIn(heading, body)
        self.assertIn("- [x]", body)

    # 4. A tampered patch after review starts a new iteration; never applied.
    def test_tampered_patch_starts_a_new_iteration(self) -> None:
        affected, case_item, patch = self._prepared_case()
        # Still applies and still satisfies the reviewed verification; only the
        # digest differs, so the sha re-check is the guard under test.
        tampered = (
            "diff --git a/f.txt b/f.txt\n"
            "--- a/f.txt\n"
            "+++ b/f.txt\n"
            "@@ -1 +1,2 @@\n"
            "-a\n"
            "+b\n"
            "+evil\n"
        )
        patch.write_text(tampered, encoding="utf-8")
        saved = resolver.apply_case(self.db, self.cfg, case_item, actor="test")
        case = resolver.case_spec(self.db.get_item(saved.id))
        self.assertEqual(case["state"], "iterating")
        self.assertNotEqual(case["state"], "applied")
        self.assertEqual(self.db.list_items(kind=ItemKind.MERGE_PR), [])

    def test_stale_patch_fails_the_apply_precheck(self) -> None:
        diff = DIFF.replace("-a\n", "-zzz\n").replace("+b\n", "+c\n")
        affected, case_item, _patch = self._prepared_case(diff=diff)
        saved = resolver.apply_case(self.db, self.cfg, case_item, actor="test")
        case = resolver.case_spec(self.db.get_item(saved.id))
        self.assertEqual(case["state"], "iterating")
        self.assertIn("git apply --check failed", case["nudge"])
        self.assertEqual(self.db.list_items(kind=ItemKind.MERGE_PR), [])

    # 5. Agree -> gate pending (class off) -> manual approval applies through the queue.
    def test_agree_path_applies_through_the_merge_lane(self) -> None:
        affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        omp = FakeOmp(
            [resolver_payload(self.base, key)],
            [review_payload(verdict="agree")],
        )
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        case = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertEqual(case["state"], "approved")
        self.assertEqual(self.db.list_gates(item_id=case_item.id, status=GateStatus.PENDING), [])
        self.assertEqual(self.db.list_items(kind=ItemKind.MERGE_PR), [])
        self.assertEqual(self.db.get_item(case_item.id).pr_url, "")

        store = AutonomyStore(None)
        report = resolver.sweep(self.db, self.cfg, {}, actor="resolver", autonomy=store)
        self.assertIn(case_item.id, report["applied"])
        saved = self.db.get_item(case_item.id)
        self.assertEqual(saved.stage, Stage.RETIRED)
        self.assertIn("/pull/42", saved.pr_url)
        job = self.db.get_item("item-merge-pr-42")
        self.assertIsNotNone(job)
        self.assertEqual(job.spec["merge"]["requester"], "resolver")
        branch = f"autofactory/{case_item.id}"
        content = _git(self.bare, "show", f"{branch}:f.txt")
        self.assertEqual(content, "b")
        applied_events = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=case_item.id)
            if event.event_type == "resolver.changeset_applied"
        ]
        self.assertEqual(len(applied_events), 1)
        # A queued merge job is a wait, not a state change: later sweeps must not
        # re-save the retired case row or bump its version.
        version = self.db.get_item(case_item.id).version
        again = resolver.sweep(self.db, self.cfg, {}, actor="resolver", autonomy=store)
        self.assertNotIn(case_item.id, again["merged"])
        self.assertEqual(self.db.get_item(case_item.id).version, version)

    def test_a_review_in_the_resolvers_session_is_refused(self) -> None:
        _affected, case_item, patch = self._prepared_case(diff=DIFF)
        case = resolver.case_spec(case_item)
        case["resolver_session"] = "session-resolver"
        omp = FakeOmp(
            [], [review_payload(verdict="agree")], review_session="session-resolver"
        )
        verdict, turn = resolver._run_reviewer(
            self.db,
            self.cfg,
            omp,
            case_item,
            case,
            iteration=1,
            patch_path=patch,
            sha=SHA,
            cost_usd=5.0,
            max_time_s=600,
            max_bytes=262_144,
            transcript_dir=self.transcripts,
            actor="test",
        )
        self.assertEqual(verdict, {})
        self.assertEqual(turn.error_class, "reviewer_session_not_independent")
        self.assertIn("own agent session", turn.error)
        self.assertEqual(turn.session_id, "session-resolver")

    def test_a_normal_pair_records_two_sessions_and_the_models_that_ran(self) -> None:
        _affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        omp = FakeOmp(
            [resolver_payload(self.base, key)],
            [review_payload(verdict="agree")],
        )
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        case = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertEqual(case["resolver_model"], "@run/resolver")
        self.assertEqual(case["review_model"], "@run/reviewer")
        self.assertTrue(case["resolver_session"])
        self.assertTrue(case["review_session"])
        self.assertNotEqual(case["resolver_session"], case["review_session"])
        events = [
            event
            for event in self.db.list_events(
                entity_type="item", entity_id=case_item.id
            )
            if event.event_type == "resolver.reviewed_agree"
        ]
        self.assertEqual(events[0].payload["resolver_session"], case["resolver_session"])
        self.assertEqual(events[0].payload["review_session"], case["review_session"])

    def test_resolver_model_is_stamped_from_the_run_not_config(self) -> None:
        _affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        omp = FakeOmp(
            [resolver_payload(self.base, key)],
            [review_payload(verdict="disagree")],
            resolver_model="@run/actual",
        )
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        case = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertEqual(case["resolver_model"], "@run/actual")
        self.assertNotEqual(
            case["resolver_model"], self.cfg.app.omp.stages["resolver"].model
        )

    def test_tainted_review_is_insufficient_evidence(self) -> None:
        affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        tainted = review_payload(
            verdict="agree", inspected=[str(self.cfg.app.paths.sessions_dir)]
        )
        omp = FakeOmp(
            [resolver_payload(self.base, key)],
            [tainted],
        )
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        case = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertEqual(case["state"], "iterating")
        self.assertEqual(case["iterations"][-1]["resolver_outcome"], "insufficient_evidence")
        self.assertFalse(self.db.list_gates(item_id=case_item.id))
        self.assertEqual(len(omp.review_calls), 2)

    def _defer_gate_to_case(self, item, case_item):
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "the flux capacitor is gone",
            details={
                "support_class": "technical",
                "question": "what next?",
                "agent_handling": {
                    "state": "waiting",
                    "tier": 2,
                    "support_item_id": case_item.id,
                },
            },
            pause_item=False,
        )
        return self.db.defer_gate(gate.id, actor="test")

    # 6b. Only the reviewer's no-fix verdict retires the affected work.
    def test_no_fix_retires_only_when_the_reviewer_agrees(self) -> None:
        affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        gate = self._defer_gate_to_case(affected, case_item)
        verdict = "the arm was retired upstream; no change in this repository clears it"
        omp = FakeOmp(
            [no_fix_payload(self.base, key, verdict)],
            [no_fix_review_payload(verdict="no_fix", reason=verdict)],
        )
        result = resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        self.assertTrue(result.ok)
        # The proposal spawned one no-patch review, never a self-approval.
        self.assertEqual(len(omp.review_calls), 1)
        self.assertIn('"recommendation": "no_fix"', omp.review_calls[0]["context"])
        case = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertEqual(case["state"], "not_fixable")
        self.assertEqual(case["no_fix_reason"], verdict)
        self.assertEqual(case["no_fix_by"], "reviewer")
        # The turn records the verdict; only the sweep retires.
        self.assertIsNot(self.db.get_item(affected.id).status, ItemStatus.RETIRED)

        report = resolver.sweep(self.db, self.cfg, {})
        self.assertIn(case_item.id, report["no_fix"])
        retired = self.db.get_item(affected.id)
        self.assertIs(retired.status, ItemStatus.RETIRED)
        self.assertEqual(self.db.get_item(case_item.id).stage, Stage.RETIRED)
        rejected = self.db.get_gate(gate.id)
        self.assertIs(rejected.status, GateStatus.REJECTED)
        self.assertIn("not fixable:", rejected.decision_note)
        self.assertIn(verdict, rejected.decision_note)
        events = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=case_item.id)
            if event.event_type == "resolver.no_fix"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["reason"], verdict)
        self.assertEqual(events[0].payload["affected"], [affected.id])
        self.assertEqual(events[0].payload["by"], "reviewer")
        # A retired no-fix case is terminal: later sweeps must not re-record the
        # verdict or bump the retired case row again.
        version = self.db.get_item(case_item.id).version
        second = resolver.sweep(self.db, self.cfg, {})
        self.assertNotIn(case_item.id, second["no_fix"])
        self.assertEqual(self.db.get_item(case_item.id).version, version)
        events = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=case_item.id)
            if event.event_type == "resolver.no_fix"
        ]
        self.assertEqual(len(events), 1)

    def test_no_fix_proposal_the_reviewer_rejects_keeps_iterating(self) -> None:
        affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        omp = FakeOmp(
            [no_fix_payload(self.base, key, "no change clears it")],
            [no_fix_review_payload(verdict="disagree")],
        )
        result = resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        self.assertTrue(result.ok)
        self.assertEqual(len(omp.review_calls), 1)
        case = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertEqual(case["state"], "iterating")
        self.assertEqual(case["iterations"][-1]["resolver_outcome"], "review_disagreed")
        self.assertIsNot(self.db.get_item(affected.id).status, ItemStatus.RETIRED)
        rows = resolver._conversation_rows(Path(case["conversation_path"]))
        self.assertEqual([row["role"] for row in rows], ["resolver", "reviewer"])
        self.assertEqual(rows[1]["verdict"], "disagree")
        self.assertIn("the work is still wanted", case["nudge"])

    def test_no_fix_without_a_reason_never_retires(self) -> None:
        affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        omp = FakeOmp(
            [{"recommendation": "no_fix", "base_sha": self.base, "anomaly_key": key}],
            [],
        )
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        case = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertEqual(case["state"], "iterating")
        self.assertEqual(case["iterations"][-1]["resolver_outcome"], "invalid_no_fix")
        self.assertIsNot(self.db.get_item(affected.id).status, ItemStatus.RETIRED)

    # 1. Consensus on the latest patch ends the conversation.
    def test_consensus_in_two_exchanges(self) -> None:
        _affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        omp = FakeOmp(
            [resolver_payload(self.base, key)] * 2,
            [review_payload(verdict="disagree"), review_payload(verdict="agree")],
        )
        for _ in range(2):
            result = resolver.run_case_turn(
                self.db,
                self.cfg,
                omp,
                self.db.get_item(case_item.id),
                repo_dir=self.repo,
                transcript_dir=self.transcripts,
                actor="support",
            )
            self.assertTrue(result.ok)
        case = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertEqual(case["state"], "approved")
        self.assertEqual(case["changeset"]["sha256"], SHA)
        gate = self.db.list_gates(item_id=case_item.id, status=GateStatus.PENDING)
        self.assertEqual(len(gate), 0)
        self.assertEqual(len(case["iterations"]), 2)
        rows = resolver._conversation_rows(Path(case["conversation_path"]))
        self.assertEqual(len(rows), 4)
        self.assertEqual([row["role"] for row in rows], ["resolver", "reviewer"] * 2)
        # The second resolver turn is handed the first reviewer disagreement.
        self.assertIn("does not test the alternative", omp.resolver_calls[1]["context"])

    # 2. The case allowance, not a round bound, ends the pair.
    def test_case_budget_exhausted_stops_and_a_higher_allowance_continues(self) -> None:
        affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        omp = FakeOmp(
            [resolver_payload(self.base, key)] * 4,
            [review_payload(verdict="disagree")] * 4,
        )
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        spec = dict(self.db.get_item(case_item.id).spec)
        spec["budget"] = {"allowed_usd": 5.0, "allowed_h": 24.0}
        self.db.update_item(case_item.id, spec=spec, actor="test")
        calls = len(omp.resolver_calls)
        result = resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        self.assertTrue(result.ok)
        self.assertEqual(len(omp.resolver_calls), calls)  # stopped before the turn
        saved = self.db.get_item(case_item.id)
        self.assertEqual(saved.stage, Stage.RETIRED)
        case = resolver.case_spec(saved)
        self.assertEqual(case["state"], "case_budget_exhausted")
        self.assertEqual(case["outcome"], "case_budget_exhausted:budget")
        self.assertEqual(case["verdict"], "case_budget_exhausted:budget")
        self.assertFalse(self.db.list_gates(item_id=affected.id))
        rows = resolver._conversation_rows(Path(case["conversation_path"]))
        self.assertEqual(len(rows), 2)
        stopped = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=case_item.id)
            if event.event_type == "resolver.stopped"
        ]
        self.assertEqual(len(stopped), 1)
        self.assertEqual(stopped[0].payload["state"], "case_budget_exhausted")
        self.assertEqual(stopped[0].payload["verdict"], "case_budget_exhausted:budget")
        self.assertEqual(stopped[0].payload["action"], "retired_with_verdict")
        self.assertEqual(stopped[0].payload["measured_usd"], 1.0)
        self.assertEqual(stopped[0].payload["allowed_usd"], 5.0)

        # Negative control: the same pair with room in its allowance continues.
        _affected2, case_item2 = self._case(key="sig:backlog:ValueError:second")
        spec2 = dict(self.db.get_item(case_item2.id).spec)
        spec2["budget"] = {"allowed_usd": 50.0, "allowed_h": 24.0}
        self.db.update_item(case_item2.id, spec=spec2, actor="test")
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item2.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        self.assertEqual(len(omp.resolver_calls), calls + 1)

    # 3. The stored cap bounds the projection, never the JSONL.
    def test_projection_honours_the_stored_cap(self) -> None:
        path = self.root / "state" / "resolver" / "item-cap" / "conversation.jsonl"
        for index in range(100):
            resolver._append_conversation(
                path,
                {
                    "n": index + 1,
                    "attempt": index + 1,
                    "role": "resolver",
                    "outcome": "proposed",
                    "reason": "x" * 400,
                    "at": "2026-01-01T00:00:00Z",
                },
            )
        rows = resolver._conversation_rows(path)
        self.assertEqual(len(rows), 100)
        first = resolver._conversation_context(rows, 16_384)
        second = resolver._conversation_context(rows, 16_384)
        self.assertEqual(first, second)
        self.assertLessEqual(len(json.dumps(first, sort_keys=True).encode()), 16_384)
        self.assertEqual(first[-1]["n"], 100)
        self.assertNotIn(1, [row["n"] for row in first])
        self.assertEqual(len(resolver._conversation_rows(path)), 100)

    # 4. A below-floor save is refused; a bad store value is clamped up.
    def test_below_the_floor_is_refused_and_a_stub_clamps(self) -> None:
        from autofactory.roles import RolesError, RolesStore

        path = self.root / "state" / "omp-roles.json"
        store = RolesStore(path)
        with self.assertRaisesRegex(RolesError, "between 16384 and 16777216"):
            store.write({"conversation_max_bytes": 4096})
        self.assertFalse(path.exists())
        self.assertEqual(store.conversation_max_bytes(), 262_144)
        stub = SimpleNamespace(
            roles_store=SimpleNamespace(conversation_max_bytes=lambda: 1024)
        )
        self.assertEqual(resolver._conversation_limit(stub), 16_384)

    # 5. No stored value means the shipped default.
    def test_unset_cap_uses_the_default(self) -> None:
        self.assertEqual(resolver._conversation_limit(SimpleNamespace()), 262_144)
        rows = [
            {"n": index, "role": "resolver", "reason": "x" * 2000}
            for index in range(1, 201)
        ]
        context = resolver._conversation_context(
            rows, resolver._conversation_limit(SimpleNamespace())
        )
        self.assertLessEqual(len(json.dumps(context, sort_keys=True).encode()), 262_144)
        self.assertLess(len(context), 200)
        self.assertEqual(context[-1]["n"], 200)

    # 7. A resumed case re-reads its conversation from disk.
    def test_transcript_reread_on_resume(self) -> None:
        _affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        omp = FakeOmp(
            [resolver_payload(self.base, key)] * 2,
            [review_payload(verdict="disagree")] * 2,
        )
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        again = self.db.get_item(case_item.id)
        case = resolver.case_spec(again)
        self.assertEqual(len(resolver._conversation_rows(Path(case["conversation_path"]))), 2)
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            again,
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        second = omp.resolver_calls[1]["context"]
        self.assertIn('"n": 1', second)
        self.assertIn("does not test the alternative", second)
        self.assertEqual(
            resolver.case_spec(self.db.get_item(case_item.id))["attempt"], 2
        )

    # 9. No patch, no review: the next resolver turn sees the reason.
    def test_insufficient_evidence_leaves_the_reviewer_out(self) -> None:
        _affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        omp = FakeOmp(
            [
                {"insufficient_evidence": True, "reason": "no log shows the trigger"},
                resolver_payload(self.base, key),
            ],
            [review_payload(verdict="agree")],
        )
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        self.assertEqual(omp.review_calls, [])
        case = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertEqual(case["state"], "iterating")
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        self.assertIn("no log shows the trigger", omp.resolver_calls[1]["context"])

    # 6c. An owner rejection is not a no-fix verdict: the case reopens with the note.
    def test_owner_rejected_fix_reopens_case_with_note(self) -> None:
        affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        omp = FakeOmp(
            [resolver_payload(self.base, key)],
            [review_payload(verdict="agree")],
        )
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        case = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertEqual(case["state"], "approved")
        gate = self.db.open_gate(
            case_item.id,
            GateType.FAILURE_TRIAGE,
            "Apply the reviewed resolver changeset",
            details={
                "boundary": "structural_change",
                "support_class": "owner",
                "decision_kind": "structural_change",
                "changeset_sha": case["changeset"]["sha256"],
                "on_approval": "apply the reviewed changeset",
                "question": "Apply the reviewed changeset?",
            },
            pause_item=False,
            actor="test",
        )
        case["state"] = "awaiting_approval"
        case["gate_id"] = gate.id
        case_item = resolver._save(self.db, self.db.get_item(case_item.id), case, actor="test")
        tech_gate = self._defer_gate_to_case(affected, case_item)
        note = "this rewrites a shipped fixture; fix the instrument instead"
        self.db.resolve_gate(
            gate.id,
            GateStatus.REJECTED,
            actor="operator",
            note=note,
        )
        report = resolver.sweep(self.db, self.cfg, {})
        self.assertIn(case_item.id, report["rejected"])
        self.assertIsNot(self.db.get_item(affected.id).status, ItemStatus.RETIRED)
        self.assertEqual(self.db.get_item(case_item.id).stage, Stage.RETIRED)
        reopened = [
            item
            for item in self.db.list_items(track=Track.SUPPORT)
            if item.id != case_item.id
            and str(resolver.case_spec(item).get("key") or "") == key
        ]
        self.assertEqual(len(reopened), 1)
        new_case = reopened[0]
        self.assertNotEqual(new_case.id, case_item.id)
        case = resolver.case_spec(new_case)
        self.assertEqual(case["evidence"][0]["rejection_note"], note)
        self.assertEqual(case["evidence"][0]["prior_case"], case_item.id)
        handoffs = [
            gate
            for gate in self.db.list_gates(item_id=affected.id)
            if gate.status is GateStatus.DEFERRED
        ]
        self.assertEqual(len(handoffs), 1)
        self.assertEqual(gates.support_item_id(handoffs[0]), new_case.id)
        self.assertIs(self.db.get_gate(tech_gate.id).status, GateStatus.REJECTED)
        events = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=affected.id)
            if event.event_type == "resolver.reopened_after_rejection"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["prior_case"], case_item.id)
        self.assertEqual(events[0].payload["case_item_id"], new_case.id)

    # 6d. Negative control: a fixable case never retires the affected work.
    def test_fixable_item_never_retires(self) -> None:
        affected, case_item = self._case()
        key = case_item.spec["resolver_case"]["key"]
        omp = FakeOmp(
            [resolver_payload(self.base, key)],
            [review_payload(verdict="agree")],
        )
        resolver.run_case_turn(
            self.db,
            self.cfg,
            omp,
            self.db.get_item(case_item.id),
            repo_dir=self.repo,
            transcript_dir=self.transcripts,
            actor="support",
        )
        self.assertEqual(self.db.list_gates(item_id=case_item.id, status=GateStatus.PENDING), [])
        report = resolver.sweep(self.db, self.cfg, {}, actor="resolver", autonomy=AutonomyStore(None))
        self.assertIn(case_item.id, report["applied"])
        refreshed = self.db.get_item(affected.id)
        self.assertIsNot(refreshed.status, ItemStatus.RETIRED)
        self.assertNotIn(refreshed.stage, {Stage.RETIRED, Stage.DONE})
        self.assertFalse(
            [
                event
                for event in self.db.list_events(entity_type="item", entity_id=affected.id)
                if event.event_type == "resolver.no_fix"
            ]
        )

    # 7. Dedup, family merge, wrong-diagnosis successor with a cited predecessor.
    def test_dedup_and_family_merge(self) -> None:
        affected, case_item = self._case()
        again = resolver.ensure_case(
            self.db, self._candidate(affected), repo_dir=self.cfg.app.paths.repo_dir, actor="test"
        )
        self.assertEqual(again.id, case_item.id)
        other = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Another affected",
            stage=Stage.FIT_ASSESSMENT,
            actor="test",
        )
        merged = resolver.ensure_case(
            self.db,
            self._candidate(other, key="sig:backlog:ValueError:other"),
            repo_dir=self.cfg.app.paths.repo_dir,
            actor="test",
        )
        self.assertEqual(merged.id, case_item.id)
        case = resolver.case_spec(self.db.get_item(case_item.id))
        self.assertIn(other.id, case["affected"])

    def test_wrong_diagnosis_successor_gets_half_budget_and_force_owner(self) -> None:
        affected, case_item = self._case()
        case = resolver.case_spec(case_item)
        case["state"] = "regressed"
        case["outcome"] = "wrong_diagnosis"
        resolver._save(self.db, case_item, case, actor="test")
        self.db.transition_item(
            case_item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            actor="test",
        )
        successor = resolver.ensure_case(
            self.db, self._candidate(affected), repo_dir=self.cfg.app.paths.repo_dir, actor="test"
        )
        self.assertEqual(successor.id, f"{case_item.id}-r1")
        successor_case = resolver.case_spec(successor)
        self.assertEqual(successor_case["prior_case"], case_item.id)
        self.assertTrue(successor_case["force_owner"])
        self.assertNotIn("budget", successor_case)

    def test_budget_exhausted_case_is_not_restarted_automatically(self) -> None:
        affected, case_item = self._case()
        case = resolver.case_spec(case_item)
        case["state"] = "turn_ceiling_exhausted"
        case["outcome"] = "turn_ceiling_exhausted:money"
        resolver._save(self.db, case_item, case, actor="test")
        self.db.transition_item(
            case_item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            actor="test",
        )
        self.assertIsNone(
            resolver.ensure_case(self.db, self._candidate(affected), repo_dir=self.cfg.app.paths.repo_dir, actor="test")
        )

    # 8. Board renders the case blocks and the iteration history.
    def test_board_renders_case_and_iterations(self) -> None:
        affected, case_item = self._case()
        case = resolver.case_spec(case_item)
        case.update(
            {
                "state": "turn_ceiling_exhausted",
                "outcome": "turn_ceiling_exhausted:money",
                "root_cause": "fixture root",
                "symptom": "fixture symptom",
                "not_fixed": ["everything else"],
                "changeset": {"sha256": "a" * 64, "files": ["f.txt"], "stat": "1 file"},
                "review": review_payload(verdict="disagree", sha="a" * 64),
                "iterations": [
                    {
                        "n": 1,
                        "resolver_outcome": "review_disagreed",
                        "verdict": "disagree",
                        "cost_usd": 2.0,
                        "duration_s": 60,
                    }
                ],
                "review_model": "@plan",
            }
        )
        resolver._save(self.db, case_item, case, actor="test")
        item = self.db.get_item(case_item.id).to_dict()
        card = cards.item_card(item, refs={"items": {affected.id: "Affected work"}, "gates": {}})
        labels = [row["label"] for row in card["fields"]]
        self.assertNotIn("Case", labels)
        self.assertIn("Anomaly", labels)
        self.assertIn("Patch sha", labels)
        anomaly = next(row["value"] for row in card["fields"] if row["label"] == "Anomaly")
        self.assertEqual(anomaly, "Resolver case for Affected work: repeated backlog failures")
        self.assertNotIn(case["key"], anomaly)
        summary = {row["label"]: row.get("text") for row in card["summary"]}
        self.assertIn("Symptom", summary)
        self.assertIn("Reviewer verdict", summary)
        self.assertTrue(any("#1:" in note for note in card["notes"]))

        gate = {
            "id": "gate-1",
            "item_id": affected.id,
            "gate_type": "failure_triage",
            "status": "pending",
            "summary": "budget exhausted",
            "details": {
                "question": "Retry or retire?",
                "resolver_case": {
                    "case_item_id": case_item.id,
                    "key": case["key"],
                    "state": "turn_ceiling_exhausted",
                    "iterations": case["iterations"],
                    "turn_budget": {"time_s": 14400, "cost_usd": 5.0, "which": "money"},
                },
            },
            "item": {"id": affected.id, "title": "Affected work"},
        }
        card = cards.technical_escalation_card(
            gate, "Affected work", {"failure": {"class": "ValueError"}}
        )
        summary = json.dumps(card["summary"])
        self.assertIn("Exhausted turn ceiling", summary)
        self.assertNotIn("Iteration 1", summary)
        resolver_text = json.dumps(card["resolver"])
        self.assertIn("Recent iterations", resolver_text)
        self.assertIn("#1", resolver_text)


    def test_ambiguity_exhaustion_retires_without_owner_card(self) -> None:
        affected, case_item = self._case()
        item = self.db.get_item(case_item.id)
        saved = resolver._exhaust(
            self.db,
            item,
            resolver.case_spec(item),
            "turn",
            actor="support",
            boundary="ambiguity",
            reason="the logs do not decide between two diagnoses",
        )
        self.assertIs(saved.stage, Stage.RETIRED)
        self.assertEqual(self.db.list_gates(item_id=affected.id), [])
        case = resolver.case_spec(saved)
        self.assertEqual(case["verdict"], "turn_ceiling_exhausted:turn")
        stopped = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=case_item.id)
            if event.event_type == "resolver.stopped"
        ]
        self.assertEqual(len(stopped), 1)
        self.assertEqual(stopped[0].payload["action"], "retired_with_verdict")

class OperatorEvictTests(unittest.TestCase):
    """The operator handoff: one case, idempotent, and it survives a sweep."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.cfg = _cfg(self.root)
        self.db = FactoryDB(self.root / "state" / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _evict(self, item, reason: str = "diagnose the failure"):
        return resolver.evict(
            self.db,
            item,
            actor="operator",
            reason=reason,
            repo_dir=self.cfg.app.paths.repo_dir,
        )

    def test_technical_case_is_not_clear_while_its_gate_is_deferred(self) -> None:
        host = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Host",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
            actor="test",
        )
        gate = self.db.open_gate(
            host.id,
            GateType.FAILURE_TRIAGE,
            "deferred technical gate",
            details={"support_class": "technical", "question": "what next?"},
            pause_item=False,
        )
        self.db.defer_gate(gate.id, actor="test")
        case = {"key": f"technical:{gate.id}", "family": "technical:unknown"}
        self.assertFalse(resolver._anomaly_clear(self.db, self.cfg, case))
        self.db.void_gate(gate.id, reason="test", actor="test")
        self.assertTrue(resolver._anomaly_clear(self.db, self.cfg, case))

    def test_operator_case_survives_sweep(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL, title="Evict me", stage=Stage.FIT_ASSESSMENT, actor="test"
        )
        subject, case, preview = self._evict(item)
        key = f"operator:{item.id}"
        self.assertEqual(case.id, resolver.case_id_for(key))
        self.assertEqual(resolver.case_spec(case)["key"], key)
        self.assertIs(case.track, Track.SUPPORT)
        self.assertIs(subject.status, ItemStatus.PARKED)
        self.assertEqual(subject.spec["resolver_evict"]["case_item_id"], case.id)
        self.assertTrue(preview.allowed)
        self.assertTrue(preview.case_exists)

        report = resolver.sweep(self.db, self.cfg, {})
        self.assertEqual(report["cleared"], [])
        survivor = self.db.get_item(case.id)
        self.assertEqual(resolver.case_spec(survivor)["state"], "new")
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.PARKED)
        self.assertFalse(
            resolver._anomaly_clear(self.db, self.cfg, resolver.case_spec(survivor))
        )
        unknown = {"key": "sig:backlog:ValueError:boom", "family": ""}
        self.assertTrue(resolver._anomaly_clear(self.db, self.cfg, unknown))

    def test_evict_reuses_the_live_case_and_writes_no_second_transition(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL, title="Evict me", stage=Stage.FIT_ASSESSMENT, actor="test"
        )
        _subject, case, _preview = self._evict(item, reason="first")
        parked = self.db.get_item(item.id)
        again, same_case, preview = self._evict(parked, reason="second")
        self.assertEqual(same_case.id, case.id)
        self.assertTrue(preview.case_exists)
        self.assertEqual(again.version, parked.version)
        self.assertEqual(
            [it.id for it in self.db.list_items() if resolver.is_case(it)], [case.id]
        )


class MergeQueueCaseTests(unittest.TestCase):
    """An ejection case lives while its merge job owns it, then releases it."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.cfg = _cfg(self.root)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _job(self, number: int = 5):
        url = f"https://github.com/example/repo/pull/{number}"
        job = self.db.create_item(
            kind=ItemKind.MERGE_PR,
            title=f"Merge PR #{number}",
            item_id=f"item-merge-pr-{number}",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
            pr_url=url,
            spec={
                "merge": {
                    "pr_number": number,
                    "pr_url": url,
                    "state": "queued",
                }
            },
            actor="test",
        )
        return self.db.transition_item(
            job.id,
            to_status=ItemStatus.BLOCKED,
            expected_status=ItemStatus.QUEUED,
            actor="test",
            reason="queue ejection exhausted",
        )

    def _case(self, job, *, key: str = "merge_queue:example/repo:5:ef043f1ece"):
        case = resolver.ensure_case(
            self.db,
            {
                "key": key,
                "family": "merge_queue_ejection",
                "kind": "merge_queue",
                "item_id": job.id,
                "evidence": {
                    "merge_item_id": job.id,
                    "pr_number": 5,
                    "class": "lost",
                    "reason": "auto-merge request vanished",
                },
            },
            actor="test",
            cfg=self.cfg,
        )
        assert case is not None
        current = self.db.get_item(job.id)
        spec = dict(current.spec) if isinstance(current.spec, dict) else {}
        merge = dict(spec.get("merge") or {})
        merge.update(
            {
                "state": "blocked",
                "queue_resolver_case": case.id,
                "queue_state": "exhausted",
                "queue_ejection_class": "lost",
                "queue_ejection_reason": "auto-merge request vanished",
                "blocked_reason": (
                    f"PR #5 left the merge queue (lost: auto-merge request vanished) "
                    f"after 2 retries; resolver case {case.id}; PR stays open"
                ),
            }
        )
        self.db.update_item(
            job.id, expected_version=current.version, spec={**spec, "merge": merge}, actor="test"
        )
        return case

    def test_active_merge_queue_case_is_a_candidate_and_survives_sweep(self) -> None:
        job = self._job()
        case = self._case(job)
        candidates = health.resolver_candidates(
            self.db, now=time.time(), grace_s=0, stuck_s=0, repeat_n=3
        )
        hit = [
            candidate
            for candidate in candidates
            if candidate["key"] == case.spec["resolver_case"]["key"]
        ]
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0]["family"], "merge_queue_ejection")
        self.assertEqual(hit[0]["kind"], "merge_queue")
        self.assertEqual(hit[0]["item_id"], job.id)
        self.assertFalse(
            resolver._anomaly_clear(self.db, self.cfg, resolver.case_spec(case))
        )
        report = resolver.sweep(self.db, self.cfg, actor="test")
        self.assertNotIn(case.id, report["cleared"])
        saved = self.db.get_item(case.id)
        self.assertEqual(resolver.case_spec(saved).get("outcome"), "")
        self.assertIsNot(saved.status, ItemStatus.RETIRED)

    def test_retiring_case_releases_merge_job_for_fresh_dispatch(self) -> None:
        job = self._job()
        case = self._case(job)
        resolver._retire_case(
            self.db, self.db.get_item(case.id), reason="fixed by repair", actor="operator"
        )
        saved = self.db.get_item(job.id)
        self.assertIs(saved.status, ItemStatus.QUEUED)
        merge = saved.spec["merge"]
        self.assertEqual(merge["state"], "queued")
        self.assertNotIn("queue_resolver_case", merge)
        self.assertNotIn("queue_state", merge)
        self.assertEqual(merge["blocked_reason"], "")
        released = self.db.list_recent_events(
            entity_type="item",
            entity_id=job.id,
            event_type="item.merge_resolver_released",
            limit=10,
        )
        self.assertEqual(len(released), 1)
        self.assertEqual(released[0].payload["disposition"], "requeued")

    def test_manual_retirement_is_released_by_the_sweep(self) -> None:
        job = self._job()
        case = self._case(job)
        self.db.transition_item(
            case.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_status=ItemStatus.QUEUED,
            actor="operator",
            reason="operator retired the case",
        )
        resolver.sweep(self.db, self.cfg, actor="resolver")
        saved = self.db.get_item(job.id)
        self.assertIs(saved.status, ItemStatus.QUEUED)
        self.assertNotIn("queue_resolver_case", saved.spec["merge"])
        self.assertNotIn("queue_state", saved.spec["merge"])

    def test_cleared_case_clears_a_linked_non_owning_job_marker(self) -> None:
        case = resolver.ensure_case(
            self.db,
            {
                "key": "merge_queue:example/repo:6:ef043f1ece",
                "family": "merge_queue_ejection",
                "kind": "merge_queue",
                "item_id": "item-merge-pr-6",
                "evidence": {"merge_item_id": "item-merge-pr-6", "pr_number": 6},
            },
            actor="test",
            cfg=self.cfg,
        )
        assert case is not None
        terminal = self.db.create_item(
            kind=ItemKind.MERGE_PR,
            title="Merge PR #6",
            item_id="item-merge-pr-6",
            track=Track.SUPPORT,
            stage=Stage.DONE,
            status=ItemStatus.DONE,
            spec={
                "merge": {
                    "pr_number": 6,
                    "state": "merged",
                    "queue_resolver_case": case.id,
                }
            },
            actor="test",
        )
        self.assertTrue(
            resolver._anomaly_clear(self.db, self.cfg, resolver.case_spec(case))
        )
        resolver.sweep(self.db, self.cfg, actor="resolver")
        saved_case = self.db.get_item(case.id)
        self.assertEqual(resolver.case_spec(saved_case).get("outcome"), "anomaly_cleared")
        saved_terminal = self.db.get_item(terminal.id)
        self.assertNotIn(
            "queue_resolver_case",
            saved_terminal.spec["merge"],
        )


if __name__ == "__main__":
    unittest.main()

"""The repair bound: four exhaustion conditions, the owner gate, and its options.

A blocked PR whose conflict keeps coming back must not loop between the merge
worker and its repair card forever. Any one of C1-C4 proves the loop is stuck;
the pass then opens one owner gate carrying the conflict evidence, and the
owner's choice (approve, reject-and-close, reject-and-leave) is applied once.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from autofactory.db import FactoryDB
from autofactory.pipeline import merge_blockers as mb
from autofactory.models import (
    GateStatus,
    GateType,
    ItemStatus,
    RunnerKind,
    Stage,
)
from autofactory.scheduler import (
    MAX_AUTO_MERGE_RETRIES,
    PR_ESCALATION_OPTIONS,
    _apply_pr_escalations,
    _pr_repair_exhausted,
    auto_retry_blocked_merges,
    classify_open_pull_requests,
)

REPO = "example/repo"
CONFLICT = "rebase onto the current base conflicted; paths: recipes/x.yaml"
SIGNATURE = "f" * 40
OLD = "2026-12-01T00:00:00Z"


def _view(number: int, branch: str, head: str = "a" * 40, **overrides):
    view = {
        "number": number,
        "state": "OPEN",
        "isDraft": False,
        "headRefName": branch,
        "url": f"https://github.com/{REPO}/pull/{number}",
        "headRefOid": head,
        "baseRefName": "main",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [],
    }
    view.update(overrides)
    return view


def _owner(db: FactoryDB, pr: int):
    item_id = f"owner-{pr}"
    return db.create_item(
        kind="model",
        title=f"Owner of PR #{pr}",
        item_id=item_id,
        track="support",
        stage="done",
        status="done",
        pr_branch=f"autofactory/{item_id}",
        pr_url=f"https://github.com/{REPO}/pull/{pr}",
        actor="test",
    )


def _job(db: FactoryDB, pr: int, *, branch: str, **merge):
    head = str(merge.get("head_sha") or "a" * 40)
    reason = str(merge.get("blocked_reason") or "")
    blocker = merge.get("blocker")
    if not isinstance(blocker, dict) and reason:
        blocker = mb.blocker_from_reason(
            reason,
            step="rebase" if "conflict" in reason.lower() else "ci",
            paths=mb.paths_from_reason(reason),
            head_sha=head,
            base_sha="b" * 40,
        )
    spec_merge = {
        "pr_number": pr,
        "pr_url": f"https://github.com/{REPO}/pull/{pr}",
        "head_branch": branch,
        "base_branch": "main",
        "requester": "test",
        "state": "queued",
        "merge_commit": "",
        "blocked_reason": "",
        "fix_item_id": f"item-merge-fix-pr-{pr}",
        "auto_retries": 0,
        "head_sha": head,
        "block_seq": 1,
        "blocked_at": OLD,
        "wait_started_at": OLD,
        "verified_conflict": True,
        **({"blocker": blocker} if blocker else {}),
        **merge,
    }
    job = db.create_item(
        kind="merge_pr",
        title=f"Merge PR #{pr}",
        item_id=f"item-merge-pr-{pr}",
        track="support",
        source="maintenance",
        stage="backlog",
        status="queued",
        pr_url=spec_merge["pr_url"],
        pr_branch=branch,
        spec={"merge": spec_merge},
        actor="test",
    )
    return db.transition_item(
        job.id,
        to_status="blocked",
        actor="test",
        reason="blocked for the test",
        updates={"spec": {"merge": {**spec_merge, "state": "blocked"}}},
    )


def _fix(
    db: FactoryDB,
    pr: int,
    *,
    branch: str,
    head: str = "a" * 40,
    status: str = "blocked",
    stage: str = "backlog",
):
    fix = db.create_item(
        kind="maintenance",
        title=f"Fix PR #{pr}",
        item_id=f"item-merge-fix-pr-{pr}",
        track="support",
        source="maintenance",
        stage="backlog",
        status="queued",
        pr_url=f"https://github.com/{REPO}/pull/{pr}",
        pr_branch=branch,
        spec={
            "merge_fix": {
                "pr_number": pr,
                "head_branch": branch,
                "head_sha": head,
                "paths": ["recipes/x.yaml"],
                "block_seq": 1,
                "blocked_at": OLD,
            }
        },
        actor="test",
    )
    if (stage, status) == ("backlog", "queued"):
        return fix
    return db.transition_item(
        fix.id, to_stage=stage, to_status=status, actor="test", reason="for the test"
    )


def _failed_run(db: FactoryDB, fix_id: str, error_class: str, attempt: int) -> None:
    run = db.create_stage_run(
        item_id=fix_id,
        stage=Stage.VERIFYING,
        attempt=attempt,
        runner_kind=RunnerKind.OMP,
    )
    db.finish_stage_run(run.id, status="failed", error_class=error_class)


class RepairBoundTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _record(self, pr: int, branch: str, *, signature: str = "") -> dict:
        row = self.db.record_published_pr(
            f"owner-{pr}",
            f"https://github.com/{REPO}/pull/{pr}",
            branch=branch,
            commit_sha="a" * 40,
        )
        assert row is not None
        if signature:
            self.db.update_pull_request(REPO, pr, conflict_signature=signature)
        return self.db.pull_request(REPO, pr) or row

    def _blocked(
        self,
        pr: int = 41,
        *,
        signature: str = SIGNATURE,
        previous: str = "",
        retries: int = 0,
        head: str = "a" * 40,
        first_blocked_at: str = OLD,
    ):
        owner = _owner(self.db, pr)
        blocker = mb.make_blocker(
            cls="conflict",
            source="rebase",
            reason=CONFLICT,
            paths=["recipes/x.yaml"],
            head_sha=head,
            base_sha="b" * 40,
        )
        blocker = {**blocker, "signature": signature, "verified_conflict": True}
        job = _job(
            self.db,
            pr,
            branch=owner.pr_branch,
            blocked_reason=CONFLICT,
            conflict_signature=signature,
            previous_conflict_signature=previous,
            first_blocked_at=first_blocked_at,
            auto_retries=retries,
            head_sha=head,
            blocker=blocker,
            verified_conflict=True,
        )
        fix = _fix(self.db, pr, branch=owner.pr_branch, head=head)
        record = self._record(pr, owner.pr_branch)
        return owner, job, fix, record

    def test_each_fix_card_bumps_repair_attempts(self) -> None:
        from autofactory.pipeline import merge as merge_mod

        owner = _owner(self.db, 40)
        self._record(40, owner.pr_branch)
        job = _job(self.db, 40, branch=owner.pr_branch, blocked_reason=CONFLICT)
        spec = job.spec
        merge_spec = dict(spec["merge"])
        first_id = merge_mod._ensure_fix_item(
            self.db,
            job,
            merge_spec,
            title="Rebase PR #40",
            paths=["recipes/x.yaml"],
            output="conflict",
            actor="test",
            reason=CONFLICT,
        )
        self.assertEqual(self.db.pull_request(REPO, 40)["repair_attempts"], 1)
        # A retired card forces a fresh one: that is a second card, a second bump.
        fix = self.db.get_item(first_id)
        self.db.transition_item(
            fix.id, to_stage="retired", to_status="retired", actor="test", reason="retired"
        )
        merge_mod._ensure_fix_item(
            self.db,
            job,
            merge_spec,
            title="Rebase PR #40",
            paths=["recipes/x.yaml"],
            output="conflict",
            actor="test",
            reason=CONFLICT,
        )
        self.assertEqual(self.db.pull_request(REPO, 40)["repair_attempts"], 2)

    def test_recurrence_on_the_same_paths_counts_as_exhaustion(self) -> None:
        _owner_item, job, fix, record = self._blocked(previous=SIGNATURE)
        run = self.db.create_stage_run(
            item_id=fix.id,
            stage=Stage.VERIFYING,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        self.db.finish_stage_run(run.id, status="succeeded")
        evidence = _pr_repair_exhausted(
            self.db, job, job.spec["merge"], record, _view(41, job.pr_branch), fix
        )
        assert evidence is not None
        self.assertIn("C1_recurrence", evidence["conditions"])
        self.assertEqual(evidence["signature"], SIGNATURE)
        self.assertEqual(evidence["previous_signature"], SIGNATURE)

    def test_two_failed_fix_card_runs_count_as_exhaustion(self) -> None:
        _owner_item, job, fix, record = self._blocked()
        _failed_run(self.db, fix.id, "validation_failed", 1)
        _failed_run(self.db, fix.id, "hygiene_error", 2)
        evidence = _pr_repair_exhausted(
            self.db, job, job.spec["merge"], record, _view(41, job.pr_branch), fix
        )
        assert evidence is not None
        self.assertIn("C2_fix_gate_failed_twice", evidence["conditions"])
        self.assertEqual(evidence["failed_fix_runs"]["count"], 2)
        self.assertEqual(
            evidence["failed_fix_runs"]["classes"], ["hygiene_error", "validation_failed"]
        )

    def test_retry_bound_with_unchanged_head_counts_as_exhaustion(self) -> None:
        _owner_item, job, fix, record = self._blocked(
            retries=MAX_AUTO_MERGE_RETRIES
        )
        evidence = _pr_repair_exhausted(
            self.db, job, job.spec["merge"], record, _view(41, job.pr_branch), fix
        )
        assert evidence is not None
        self.assertIn("C3_retry_bound_head_unchanged", evidence["conditions"])
        self.assertEqual(evidence["auto_retries"], MAX_AUTO_MERGE_RETRIES)

    def test_terminal_card_and_frozen_head_counts_as_exhaustion(self) -> None:
        owner = _owner(self.db, 42)
        job = _job(
            self.db,
            42,
            branch=owner.pr_branch,
            blocked_reason=CONFLICT,
            conflict_signature=SIGNATURE,
            first_blocked_at=OLD,
            head_sha="a" * 40,
        )
        fix = _fix(self.db, 42, branch=owner.pr_branch, status="blocked")
        fix = self.db.transition_item(
            fix.id, to_status="parked", actor="test", reason="parked for the test"
        )
        record = self._record(42, owner.pr_branch)
        evidence = _pr_repair_exhausted(
            self.db, job, job.spec["merge"], record, _view(42, job.pr_branch), fix
        )
        assert evidence is not None
        self.assertIn("C4_terminal_card_head_frozen", evidence["conditions"])

    def test_a_moved_head_is_not_exhaustion(self) -> None:
        """Every condition is one head comparison away from true; a moved head refuses."""
        owner = _owner(self.db, 43)
        job = _job(
            self.db,
            43,
            branch=owner.pr_branch,
            blocked_reason=CONFLICT,
            conflict_signature=SIGNATURE,
            previous_conflict_signature=SIGNATURE,
            first_blocked_at=OLD,
            auto_retries=MAX_AUTO_MERGE_RETRIES,
            head_sha="a" * 40,
        )
        fix = _fix(self.db, 43, branch=owner.pr_branch, head="a" * 40, status="blocked")
        self.db.transition_item(
            fix.id, to_status="parked", actor="test", reason="parked for the test"
        )
        fix = self.db.get_item(fix.id)
        record = self._record(43, owner.pr_branch)
        # No stage run since the block, so C1 cannot fire either.
        moved = _view(43, job.pr_branch, head="b" * 40)
        self.assertIsNone(
            _pr_repair_exhausted(
                self.db, job, job.spec["merge"], record, moved, fix
            )
        )

    def test_repair_bound_closes_pr_with_conflict_verdict(self) -> None:
        owner, job, fix, record = self._blocked(retries=MAX_AUTO_MERGE_RETRIES)
        view = _view(
            41, owner.pr_branch, mergeable="CONFLICTING", mergeStateStatus="DIRTY"
        )
        closed: list[tuple[int, str]] = []
        with mock.patch(
            "autofactory.scheduler._close_pull_request",
            side_effect=lambda number, comment, **_: closed.append((number, comment)),
        ):
            report = auto_retry_blocked_merges(self.db, views=[view], actor="policy")
        self.assertEqual(
            [entry["conditions"] for entry in report["escalated"]],
            [["C3_retry_bound_head_unchanged"]],
        )
        self.assertEqual([number for number, _ in closed], [41])
        self.assertIn(SIGNATURE[:12], closed[0][1])
        self.assertIn("recipes/x.yaml", closed[0][1])
        gates = self.db.list_gates(item_id=owner.id, gate_type=GateType.FAILURE_TRIAGE)
        self.assertEqual(gates, [])
        events = [
            event
            for event in self.db.list_events(entity_type="pr", entity_id="41")
            if event.event_type == "pr.conflict_verdict"
        ]
        self.assertEqual(len(events), 1)
        payload = events[0].payload
        self.assertEqual(payload["signature"], SIGNATURE)
        self.assertEqual(payload["pr_number"], 41)
        self.assertEqual(payload["blocked_reason"], CONFLICT)
        self.assertEqual(payload["fix_item_id"], fix.id)
        self.assertEqual(payload["conditions"], ["C3_retry_bound_head_unchanged"])
        self.assertIs(self.db.get_item(fix.id).stage, Stage.RETIRED)
        self.assertEqual(
            (record_state := self.db.pull_request(REPO, 41))["state"], "closed"
        )
        self.assertEqual(record_state["closed_reason"], "conflict_verdict")
        escalated = self.db.get_item(job.id)
        self.assertTrue(escalated.spec["merge"]["conflict_verdict"])

    def test_conflict_verdict_pr_is_never_requeued(self) -> None:
        owner, job, fix, record = self._blocked(retries=MAX_AUTO_MERGE_RETRIES)
        conflict_view = _view(
            41, owner.pr_branch, mergeable="CONFLICTING", mergeStateStatus="DIRTY"
        )
        with mock.patch("autofactory.scheduler._close_pull_request"):
            auto_retry_blocked_merges(
                self.db, views=[conflict_view], actor="policy"
            )
            again = auto_retry_blocked_merges(
                self.db, views=[conflict_view], actor="policy"
            )
        self.assertEqual(again["retried"], [])
        self.assertEqual(again["escalated"], [])
        self.assertIn("pr_conflict_verdict", [row["reason"] for row in again["skipped"]])
        plan = classify_open_pull_requests(
            self.db, views=[_view(41, owner.pr_branch)], lane_cap=1
        )
        self.assertEqual(plan["rows"][0]["reason"], "conflict_verdict")
        self.assertEqual(plan["rows"][0]["action"], "wait")

    def _escalated_gate(self, pr: int = 41):
        owner, job, fix, record = self._blocked(pr, retries=MAX_AUTO_MERGE_RETRIES)
        evidence = _pr_repair_exhausted(
            self.db, job, job.spec["merge"], record, _view(pr, owner.pr_branch), fix
        )
        gate = self.db.open_gate(
            owner.id,
            GateType.FAILURE_TRIAGE,
            f"PR #{pr} is stuck: the repair loop cannot clear its conflict",
            details={
                "boundary": "structural_change",
                "decision_kind": "structural_change",
                "support_class": "owner",
                "agent_options": list(PR_ESCALATION_OPTIONS),
                "conflict": dict(evidence or {}),
                "pr_escalation": {"pr_number": pr, "repo": REPO},
                "question": "Approve one more repair, close, or leave open?",
            },
            pause_item=False,
            actor="test",
        )
        spec = job.spec
        self.db.update_item(
            job.id,
            actor="test",
            spec={
                **spec,
                "merge": {
                    **spec["merge"],
                    "escalated": True,
                    "escalation_gate_id": gate.id,
                    "escalation_decision": "",
                },
            },
        )
        return owner, job, gate

    def test_approve_option_rearms_once_with_the_instruction(self) -> None:
        owner, job, gate = self._escalated_gate()
        self.db.resolve_gate(
            gate.id,
            GateStatus.APPROVED,
            actor="operator",
            note="merge the newer recipe line",
            details={"chosen_option": "approve"},
        )
        report = _apply_pr_escalations(
            self.db, repo_dir=None, gh_bin="gh", actor="policy"
        )
        self.assertEqual([entry["option"] for entry in report["applied"]], ["retry"])
        rearmed = self.db.get_item(job.id)
        merge = rearmed.spec["merge"]
        self.assertIs(rearmed.status, ItemStatus.QUEUED)
        self.assertFalse(merge["escalated"])
        self.assertEqual(merge["escalation_decision"], "retry")
        self.assertEqual(merge["escalation_note"], "merge the newer recipe line")
        self.assertEqual(merge["auto_retries"], MAX_AUTO_MERGE_RETRIES - 1)
        # Applying the same gate again is a no-op.
        again = _apply_pr_escalations(
            self.db, repo_dir=None, gh_bin="gh", actor="policy"
        )
        self.assertEqual(again["applied"], [])

    def test_reject_and_close_closes_with_the_conflict_evidence(self) -> None:
        owner, job, gate = self._escalated_gate()
        self.db.resolve_gate(gate.id, GateStatus.REJECTED, actor="operator", note="")
        closed: list[tuple[int, str]] = []
        with mock.patch(
            "autofactory.scheduler._close_pull_request",
            side_effect=lambda number, comment, **_: closed.append((number, comment)),
        ):
            report = _apply_pr_escalations(
                self.db, repo_dir=Path("/tmp"), gh_bin="gh", actor="policy"
            )
        self.assertEqual([entry["option"] for entry in report["applied"]], ["reject-and-close"])
        self.assertEqual([number for number, _ in closed], [41])
        comment = closed[0][1]
        self.assertIn("Closed by the owner", comment)
        self.assertIn(SIGNATURE[:12], comment)
        self.assertIn("recipes/x.yaml", comment)
        record = self.db.pull_request(REPO, 41)
        self.assertEqual((record["state"], record["closed_reason"]), ("closed", "owner_declined"))
        self.assertTrue(record["terminal_at"])
        self.assertEqual(
            self.db.get_item(job.id).spec["merge"]["escalation_decision"],
            "reject-and-close",
        )

    def test_reject_and_leave_keeps_the_pr_open_and_stops_retrying(self) -> None:
        owner, job, gate = self._escalated_gate()
        self.db.resolve_gate(
            gate.id,
            GateStatus.REJECTED,
            actor="operator",
            note="leave it for me",
            details={"chosen_option": "reject-and-leave"},
        )
        report = _apply_pr_escalations(
            self.db, repo_dir=None, gh_bin="gh", actor="policy"
        )
        self.assertEqual([entry["option"] for entry in report["applied"]], ["reject-and-leave"])
        record = self.db.pull_request(REPO, 41)
        self.assertNotIn(record["state"], {"merged", "closed"}, "the PR stays open")
        self.assertEqual(record["terminal_at"], "")
        self.assertEqual(record["closed_reason"], "owner_declined_open")
        merge = self.db.get_item(job.id).spec["merge"]
        self.assertTrue(merge["escalated"])
        self.assertEqual(merge["escalation_decision"], "reject-and-leave")
        again = auto_retry_blocked_merges(
            self.db, views=[_view(41, owner.pr_branch)], actor="policy"
        )
        self.assertEqual(again["retried"], [])
        self.assertIn("retry_escalated", [row["reason"] for row in again["skipped"]])


if __name__ == "__main__":
    unittest.main()

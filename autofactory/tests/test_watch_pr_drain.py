"""The PR-drain detector: a factory PR the reconcile pass stopped observing.

``last_checked_at`` is the pass's heartbeat for that PR, not the PR's age, so a
stale stamp proves the drain is blind (gh unreachable, ``pr_merge`` off, or the
daemon down). The finding is report-only: no repair, no decision turn.
"""

from __future__ import annotations

from datetime import datetime, timezone
import unittest

from autofactory.watch import repairs
from autofactory.watch.detectors import Finding, detectors, pr_drain_stalled
from autofactory.watch.handler import INERT_DETECTORS

NOW = 1_800_000_000.0
STALE_S = 6 * 3600.0


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def snapshot(**overrides):
    base = {
        "now": NOW,
        "items": [],
        "runs": [],
        "open_runs": [],
        "gates": [],
        "leases": [],
        "scheduled": [],
        "scheduler": {"paused": False},
        "deploy": {"deployed_head": "a" * 40, "origin_head": "a" * 40},
        "queue": {"depth": 0, "online_runners": 6},
        "run_evidence": {},
        "thresholds": {"pr_stale_s": STALE_S},
        "pull_requests": [],
    }
    base.update(overrides)
    return base


def record(number=480, *, state="green", factory=1, age_s=STALE_S + 3600, branch="autofactory/x"):
    return {
        "repo": "example/repo",
        "number": number,
        "item_id": "owner-480",
        "head_branch": branch,
        "base_branch": "main",
        "head_sha": "a" * 40,
        "state": state,
        "gate_verdict": "green",
        "factory": factory,
        "last_checked_at": iso(NOW - age_s),
        "first_seen_at": iso(NOW - age_s - 60),
        "repair_attempts": 0,
        "merge_item_id": "",
        "owner_basis": "item_done",
        "escalation_gate_id": "",
        "closed_reason": "",
        "terminal_at": "",
        "conflict_signature": "",
    }


class PrDrainStalledTests(unittest.TestCase):
    def test_stale_record_raises_one_report_only_finding(self) -> None:
        findings = pr_drain_stalled(snapshot(pull_requests=[record()]))
        self.assertEqual(len(findings), 1)
        finding = findings[0]
        self.assertIsInstance(finding, Finding)
        self.assertEqual(finding.detector, "pr_drain_stalled")
        self.assertEqual(finding.severity, "warn")
        self.assertEqual(finding.subject, "pr_drain_stalled:480")
        self.assertEqual(finding.evidence["pr_number"], 480)
        self.assertEqual(finding.evidence["branch"], "autofactory/x")
        self.assertEqual(finding.evidence["state"], "green")
        self.assertGreater(finding.evidence["age_s"], STALE_S)
        self.assertEqual(
            [row.detector for row in detectors(snapshot(pull_requests=[record()]))],
            ["pr_drain_stalled"],
        )

    def test_fresh_record_and_foreign_branch_are_silent(self) -> None:
        rows = [
            record(481, age_s=60),
            record(482, state="merged", age_s=STALE_S * 4),
            record(483, factory=0, age_s=STALE_S * 4, branch="agent/other-session"),
        ]
        self.assertEqual(pr_drain_stalled(snapshot(pull_requests=rows)), [])
        self.assertEqual(pr_drain_stalled(snapshot()), [], "no records is no evidence")

    def test_no_repair_is_dispatched_for_the_finding(self) -> None:
        snap = snapshot(pull_requests=[record()])
        finding = pr_drain_stalled(snap)[0]
        self.assertIsNone(repairs.apply_allowlist(object(), finding, snap))
        self.assertIn(finding.detector, INERT_DETECTORS)


if __name__ == "__main__":
    unittest.main()

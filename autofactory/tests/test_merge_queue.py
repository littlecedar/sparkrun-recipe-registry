"""Tests for GitHub merge-queue probes, ejection evidence, adaptive drain math."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from autofactory.db import FactoryDB
from autofactory.pipeline import merge_queue as mq


def _gh_run(*responses: tuple[int, str, str]):
    calls: list[list[str]] = []

    def run(argv):
        calls.append(list(argv))
        index = min(len(calls) - 1, len(responses) - 1)
        return responses[index]

    return run, calls


def _json_run(payload: object, rc: int = 0):
    def run(argv):
        run.calls.append(list(argv))  # type: ignore[attr-defined]
        return rc, json.dumps(payload), ""

    run.calls = []  # type: ignore[attr-defined]
    return run


class MergeQueueProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.db = FactoryDB(self.tmp / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_snapshot_parses_membership_entries_and_configuration(self) -> None:
        payload = {
            "data": {
                "repository": {
                    "pullRequests": {
                        "nodes": [
                            {"number": 3, "isInMergeQueue": True, "autoMergeRequest": None},
                            {"number": 4, "isInMergeQueue": False, "autoMergeRequest": {"enabledAt": "x"}},
                        ]
                    },
                    "mergeQueue": {
                        "configuration": {
                            "maximumEntriesToMerge": 5,
                            "minimumEntriesToMerge": 2,
                            "maximumEntriesToBuild": 3,
                            "mergingStrategy": "HEADGREEN",
                            "mergeMethod": "MERGE",
                        },
                        "entries": {
                            "nodes": [
                                {
                                    "position": 1,
                                    "state": "AWAITING_CHECKS",
                                    "enqueuedAt": "2026-12-19T00:00:00Z",
                                    "solo": False,
                                    "headCommit": {"oid": "h" * 40},
                                    "baseCommit": {"oid": "b" * 40},
                                    "pullRequest": {"number": 3},
                                }
                            ]
                        },
                    },
                }
            }
        }
        run = _json_run(payload)
        snap = mq.queue_snapshot("gh", "owner/repo", base="main", gh_run=run)
        self.assertEqual(snap["queued"], {3})
        self.assertEqual(snap["armed_pending"], {4})
        self.assertEqual(snap["configuration"]["maximum_entries_to_merge"], 5)
        self.assertEqual(snap["configuration"]["minimum_entries_to_merge"], 2)
        self.assertEqual(snap["configuration"]["strategy"], "HEADGREEN")
        entry = snap["entries"][0]
        self.assertEqual(entry["pr_number"], 3)
        self.assertEqual(entry["position"], 1)
        self.assertEqual(entry["head_sha"], "h" * 40)
        self.assertEqual(entry["state"], "AWAITING_CHECKS")

    def test_probe_parses_entry_heads_and_queue_config(self) -> None:
        payload = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "id": "PR_node_7",
                        "isInMergeQueue": True,
                        "headRefOid": "a" * 40,
                        "autoMergeRequest": {"enabledAt": "x"},
                        "mergeQueueEntry": {
                            "state": "AWAITING_CHECKS",
                            "position": 2,
                            "enqueuedAt": "2026-12-19T00:00:00Z",
                            "estimatedTimeToMerge": 90,
                            "solo": False,
                            "headCommit": {"oid": "g" * 40},
                            "baseCommit": {"oid": "m" * 40},
                        },
                    },
                    "mergeQueue": {
                        "configuration": {
                            "maximumEntriesToMerge": 4,
                            "minimumEntriesToMerge": 1,
                        },
                        "entries": {
                            "nodes": [
                                {
                                    "position": 1,
                                    "state": "AWAITING_CHECKS",
                                    "pullRequest": {"number": 6},
                                },
                                {
                                    "position": 2,
                                    "state": "AWAITING_CHECKS",
                                    "pullRequest": {"number": 7},
                                },
                            ]
                        },
                    },
                }
            }
        }
        run = _json_run(payload)
        probe = mq.probe_pr_queue("gh", "owner/repo", 7, gh_run=run)
        self.assertTrue(probe["in_queue"])
        self.assertTrue(probe["auto_merge"])
        self.assertEqual(probe["pr_id"], "PR_node_7")
        self.assertEqual(probe["position"], 2)
        self.assertEqual(probe["group_head"], "g" * 40)
        self.assertEqual(probe["entry_state"], "AWAITING_CHECKS")
        self.assertEqual(probe["configuration"]["maximum_entries_to_merge"], 4)
        self.assertEqual([e["pr_number"] for e in probe["entries"]], [6, 7])

    def test_probe_marks_queue_membership_from_the_entry_list(self) -> None:
        payload = {
            "data": {
                "repository": {
                    "pullRequest": {
                        "id": "PR_node_7",
                        "isInMergeQueue": False,
                        "headRefOid": "a" * 40,
                        "autoMergeRequest": None,
                        "mergeQueueEntry": None,
                    },
                    "mergeQueue": {
                        "configuration": {"maximumEntriesToMerge": 4},
                        "entries": {
                            "nodes": [
                                {
                                    "position": 1,
                                    "state": "AWAITING_CHECKS",
                                    "enqueuedAt": "2026-12-19T00:00:00Z",
                                    "solo": False,
                                    "headCommit": {"oid": "g" * 40},
                                    "baseCommit": {"oid": "m" * 40},
                                    "pullRequest": {"number": 7},
                                }
                            ]
                        },
                    },
                }
            }
        }
        probe = mq.probe_pr_queue(
            "gh", "owner/repo", 7, gh_run=_json_run(payload)
        )

        self.assertTrue(probe["in_queue"])
        self.assertEqual(probe["pr_id"], "PR_node_7")
        self.assertEqual(probe["entry_state"], "AWAITING_CHECKS")
        self.assertEqual(probe["position"], 1)
        self.assertEqual(probe["group_head"], "g" * 40)

    def test_probe_fails_closed_on_errors_and_non_json(self) -> None:
        for response in (
            (1, "", "boom"),
            (0, "not json", ""),
            (0, json.dumps({"errors": [{"message": "nope"}]}), ""),
            (0, json.dumps({"data": {}}), ""),
        ):
            run, _ = _gh_run(response)
            with self.assertRaises(mq.PullRequestListError):
                mq.probe_pr_queue("gh", "owner/repo", 1, gh_run=run)

    def test_dequeue_mutation_needs_no_repository_payload(self) -> None:
        run = _json_run(
            {"data": {"dequeuePullRequest": {"mergeQueueEntry": {"id": "E1"}}}}
        )
        failure = mq.dequeue_pull_request("gh", "PR_node_1", gh_run=run)
        self.assertEqual(failure, "")
        query = " ".join(run.calls[0])
        self.assertIn("dequeuePullRequest", query)
        self.assertIn("PR_node_1", query)
        bad = _json_run(
            {"data": {"dequeuePullRequest": None}}, rc=1
        )
        self.assertTrue(mq.dequeue_pull_request("gh", "PR_node_1", gh_run=bad))
        self.assertTrue(mq.dequeue_pull_request("gh", "").strip())

    def test_ejection_evidence_classes(self) -> None:
        conflict = mq.probe_ejection_evidence(
            "gh", "owner/repo", 1, merge_state="BEHIND", gh_run=None
        )
        self.assertEqual(conflict["class"], "conflict")

        red_run = _json_run(
            {
                "check_runs": [
                    {"name": "gate", "status": "COMPLETED", "conclusion": "FAILURE"}
                ]
            }
        )
        red = mq.probe_ejection_evidence(
            "gh", "owner/repo", 1, pr_head="a" * 40, gh_run=red_run
        )
        self.assertEqual(red["class"], "red")
        self.assertIn("gate", red["reason"])

        flake_run, calls = _gh_run(
            (
                0,
                json.dumps(
                    {
                        "check_runs": [
                            {
                                "name": "gate",
                                "status": "COMPLETED",
                                "conclusion": "CANCELLED",
                            }
                        ]
                    }
                ),
                "",
            ),
            (0, "[]", ""),
        )
        flake = mq.probe_ejection_evidence(
            "gh", "owner/repo", 1, pr_head="a" * 40, gh_run=flake_run
        )
        self.assertEqual(flake["class"], "flake")
        self.assertGreaterEqual(len(calls), 1)

        timeline_run, _ = _gh_run(
            (0, json.dumps({"check_runs": []}), ""),
            (
                0,
                json.dumps(
                    [
                        {
                            "event": "removed_from_merge_queue",
                            "reason": "branch conflict with base",
                        }
                    ]
                ),
                "",
            ),
        )
        timeline = mq.probe_ejection_evidence(
            "gh", "owner/repo", 1, pr_head="a" * 40, gh_run=timeline_run
        )
        self.assertEqual(timeline["class"], "conflict")
        self.assertIn("removed_from_merge_queue", "removed_from_merge_queue")
        self.assertIn("merge queue removed", timeline["reason"])

        unknown = mq.probe_ejection_evidence(
            "gh", "owner/repo", 1, gh_run=None
        )
        self.assertEqual(unknown["class"], "unknown")

    def test_measure_samples_median_and_adaptive_budget_drift(self) -> None:
        runs = {
            "workflow_runs": [
                {"run_started_at": "2026-12-19T00:00:00Z", "updated_at": "2026-12-19T00:02:00Z"},
                {"run_started_at": "2026-12-19T00:00:00Z", "updated_at": "2026-12-19T00:06:00Z"},
                {"run_started_at": "2026-12-19T00:00:00Z", "updated_at": "2026-12-19T00:04:00Z"},
            ]
        }
        run = _json_run(runs)
        median, samples = mq.measure_merge_group_seconds(
            "gh", "owner/repo", gh_run=run, sample=3
        )
        self.assertEqual(median, 240)
        self.assertEqual(sorted(samples), [120, 240, 360])
        self.assertIn("event=merge_group", " ".join(run.calls[0]))

        no_slug = mq.measure_merge_group_seconds("gh", "", gh_run=run)
        self.assertEqual(no_slug, (None, []))
        self.assertEqual(mq.last_merge_group_seconds("gh", "owner/repo", gh_run=run), 240)

        budget, rebased = mq.adaptive_wait_budget(4, 240)
        self.assertEqual(budget, 4 * 240 * 1.5 + 240)
        self.assertFalse(rebased)
        smaller, rebased = mq.adaptive_wait_budget(
            4, 240, previous_budget=budget
        )
        self.assertEqual(smaller, budget)
        self.assertFalse(rebased)
        drifted, rebased = mq.adaptive_wait_budget(
            4, 600, drift_ratio=0.5, previous_budget=budget
        )
        self.assertTrue(rebased)
        self.assertGreater(drifted, budget)
        same_budget, rebased = mq.adaptive_wait_budget(
            6, 240, previous_budget=budget, previous_depth=4, current_depth=6
        )
        self.assertTrue(rebased)
        self.assertGreater(same_budget, budget)

    def test_queue_events_fold_with_waited_time(self) -> None:
        mq.emit_queue_event(
            self.db, 5, "pr.merge_queue_enqueued",
            {"head_sha": "a" * 40, "batch_id": "b1", "position": 1, "at": 100.0},
        )
        mq.emit_queue_event(
            self.db, 5, "pr.merge_queue_entered",
            {"head_sha": "a" * 40, "group_head": "g" * 40, "position": 2, "at": 110.0},
        )
        mq.emit_queue_event(
            self.db, 5, "pr.merge_queue_ejected",
            {"head_sha": "a" * 40, "reason": "boom", "at": 160.0},
        )
        mq.emit_queue_event(
            self.db, 5, "pr.merge_queue_rearmed",
            {"head_sha": "a" * 40, "at": 170.0},
        )
        mq.emit_queue_event(
            self.db, 6, "pr.merge_queue_enqueued",
            {"head_sha": "c" * 40, "at": 180.0},
        )
        states = mq.merge_queue_states(self.db, now=200.0)
        self.assertEqual(set(states), {5, 6})
        self.assertEqual(states[5]["state"], "armed")
        self.assertEqual(states[5]["ejections"], 1)
        self.assertEqual(states[5]["ejection_reason"], "boom")
        self.assertEqual(states[5]["group_head"], "g" * 40)
        self.assertEqual(states[5]["waited_s"], 30)
        only = mq.merge_queue_states(self.db, [6], now=200.0)
        self.assertEqual(set(only), {6})
        self.assertEqual(only[6]["state"], "armed")


if __name__ == "__main__":
    unittest.main()

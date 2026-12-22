"""Pure card-model checks: titles, field tables, estimates, evidence, raw json."""

from __future__ import annotations

import json
import unittest

from autofactory.webdjango import cards
from autofactory.webdjango.labels import human_block


def gate(gate_type: str = "post_fit", *, details: dict | None = None, **extra) -> dict:
    payload = {
        "id": "gate-1",
        "item_id": "item-1",
        "gate_type": gate_type,
        "status": "pending",
        "summary": "Inclusion recommendation=ship for Qwen4-35B-A3B",
        "requested_at": "2026-12-06T09:00:00Z",
        "details": details or {},
        "item": {"id": "item-1", "title": "Qwen4-35B", "model_repo": "org/model"},
    }
    payload.update(extra)
    return payload


class HumanBlockTests(unittest.TestCase):
    def test_labels_units_and_unknown_keys(self) -> None:
        rows = human_block(
            {
                "estimate_h": 4,
                "cost_usd": 0.4,
                "ttr_s": 12.5,
                "unknown_key": "value",
                "nested": {"waiting_reason": "no workers"},
            }
        )
        by_label = {row["label"]: row["value"] for row in rows}
        self.assertEqual(by_label["Estimate"], "4h")
        self.assertEqual(by_label["Cost"], "$0.40")
        self.assertEqual(by_label["Time to readiness"], "12.5s")
        self.assertEqual(by_label["Unknown key"], "value")
        self.assertEqual(by_label["Nested · Waiting reason"], "no workers")

    def test_depth_and_scalar_bounds(self) -> None:
        deep = {"a": {"b": {"c": {"d": {"e": "too deep"}}}}}
        rows = human_block(deep)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["label"], "A · B · C · D")
        self.assertIn("too deep", rows[0]["value"])
        long_rows = human_block({"summary": "x" * 5000})
        self.assertLessEqual(len(long_rows[0]["value"]), 2000)

    def test_list_of_dicts_labels_each_entry(self) -> None:
        rows = human_block({"agent_updates": [{"tier": 1}, {"tier": 2}]})
        labels = [row["label"] for row in rows]
        self.assertEqual(labels, ["Agent updates 1 · Tier", "Agent updates 2 · Tier"])


class GateCardTests(unittest.TestCase):
    def test_working_claim_requires_an_active_run(self) -> None:
        support = {"status": "running", "stage": "verifying", "active_run": False}
        needs = cards._needs_text(
            "technical", "active", False, "pending", support, "", "", True
        )
        self.assertNotIn("working", needs)
        support["active_run"] = True
        self.assertIn(
            "working now",
            cards._needs_text(
                "technical", "active", False, "pending", support, "", "", True
            ),
        )
        queued = {"status": "queued", "stage": "verifying", "active_run": False}
        self.assertEqual(
            cards._needs_text(
                "technical", "active", False, "pending", queued, "", "", True
            ),
            "a free slot for the agent's next turn.",
        )


        sentence = cards.delegated_sentence(
            {},
            {},
            {
                "status": "queued",
                "queue_position": 22,
                "queue_binding": "unresolved_gate:gate-f4acea2247c4",
                "queue_gate": {"support_class": "technical", "stage": "verifying"},
            },
        )
        self.assertEqual(
            sentence,
            "Queued at position 22, held by an open technical escalation on the verification step.",
        )
        self.assertNotIn("unresolved_gate", sentence)
        self.assertNotIn("gate-f4acea", sentence)


    def test_title_derives_from_type_and_item_never_summary(self) -> None:
        payload = gate("ship_or_retire", details={"recommendation": "ship"})
        card = cards.gate_card(payload)
        # The title is the item's own name; the gate type lives in the kicker.
        self.assertEqual(card["title"], "Qwen4-35B")
        self.assertEqual(card["kicker"], "Needs your decision · ship or retire")
        self.assertNotIn("=", card["title"])
        self.assertNotIn("recommendation", card["title"].lower())
        by_label = {row["label"]: row["value"] for row in card["fields"]}
        self.assertEqual(by_label["Recommendation"], "ship")
        # The title already names this item, so no duplicate Item row.
        self.assertNotIn("Item", by_label)
        self.assertIn("recommendation=ship", card["summary"][0]["text"])

    def test_owner_and_technical_why_and_status(self) -> None:
        owner = cards.gate_card(
            gate("ship_or_retire", details={"recommendation": "ship"})
        )
        self.assertEqual(owner["class"], "owner")
        self.assertIn("needs your decision", owner["why"])
        self.assertEqual(owner["status_indicator"], "Owner approval needed")

        technical = cards.gate_card(
            gate(
                "failure_triage",
                details={"origin": "support_agent", "decision_kind": "strategy", "question": "which knob?"},
            )
        )
        self.assertEqual(technical["class"], "technical")
        self.assertIn("technical failure it handles itself", technical["why"])
        self.assertEqual(technical["status_indicator"], "Tier 1 · waiting")
        self.assertEqual(technical["summary"][0]["text"], "which knob?")

    def test_tier3_leads_with_question_and_what_was_tried(self) -> None:
        payload = gate(
            "failure_triage",
            details={
                "question": "Approve the spend for a new image?",
                "agent_handling": {"state": "escalated", "tier": 3},
                "tier_history": [{"tier": 1, "state": "resolved", "reason": "retry failed"}],
            },
        )
        card = cards.gate_card(payload, "technical")
        self.assertEqual(card["title"], "Technical escalation: unstructured technical failure")
        labels = [block["label"] for block in card["summary"]]
        self.assertEqual(labels[0], "What failed")
        self.assertEqual(labels[-1], "What it needs")
        self.assertIn("Approve the spend for a new image?", card["summary"][-1]["text"])
        self.assertIn("Tier 3", card["status_indicator"])
        self.assertEqual(
            [action["id"] for action in card["actions"]], ["retry", "park", "retire"]
        )

    def test_tier3_waiting_is_not_an_escalation(self) -> None:
        payload = gate(
            "failure_triage",
            details={"support_class": "technical", "agent_handling": {"state": "waiting", "tier": 3}},
        )
        card = cards.gate_card(payload, "technical")
        self.assertEqual(card["status_indicator"], "Tier 3 · waiting")
        self.assertEqual(card["title"], "Qwen4-35B")
        self.assertEqual(card["kicker"], "Technical support · tier 3")
        self.assertFalse(any(block["label"] == "Agent question" for block in card["summary"]))

    def test_last_agent_update_is_humanized_and_not_duplicated(self) -> None:
        payload = gate(
            "failure_triage",
            details={
                "support_class": "technical",
                "agent_handling": {"state": "waiting", "tier": 2},
                "agent_updates": [
                    {"at": "2026-12-06T10:00:00Z", "text": "agent started the backlog turn", "tier": 2}
                ],
            },
        )
        card = cards.gate_card(payload, "technical")
        by_label = {row["label"]: row["value"] for row in card["fields"]}
        self.assertEqual(
            by_label["Last agent update"],
            "2026-12-06 10:00 · agent started the backlog turn",
        )
        self.assertFalse(any(label.startswith("Agent updates") for label in by_label))

    def test_owner_deferred_card_renders_instruction_and_agent_update(self) -> None:
        payload = gate(
            "ship_or_retire",
            status="deferred",
            details={
                "operator_instruction": "Please repair the recipe and retry the boot.",
                "agent_handling": {"state": "active", "tier": 1},
                "agent_updates": [
                    {"at": "2026-12-06T10:00:00Z", "text": "agent planned authoring", "tier": 2}
                ],
            },
        )
        card = cards.gate_card(payload, "owner")
        notes = " | ".join(card["notes"])
        self.assertIn("Your instruction: Please repair the recipe and retry the boot.", notes)
        self.assertIn("Agent update: 2026-12-06 10:00 · agent planned authoring", notes)
        self.assertFalse(any(row["label"] == "Operator instruction" for row in card["fields"]))

    def test_every_gate_card_has_estimates_and_evidence_or_note(self) -> None:
        for gate_type in ("post_fit", "ship_or_retire", "license_unlock", "asset_acquisition", "failure_triage"):
            with self.subTest(gate_type=gate_type):
                card = cards.gate_card(gate(gate_type))
                self.assertTrue(card["estimates"]["time"])
                self.assertTrue(card["estimates"]["basis"])
                self.assertTrue(card["evidence"] or card["evidence_note"])
                self.assertIsInstance(json.loads(card["raw_json"]), dict)

    def test_human_fields_include_requested_time_and_evidence_links(self) -> None:
        payload = gate(
            "license_unlock",
            details={
                "signature": "http-403",
                "signature_detail": "403 Client Error: Forbidden",
                "model_card_url": "https://huggingface.co/org/model",
            },
        )
        card = cards.gate_card(payload)
        text = " ".join(f"{row['label']}: {row['value']}" for row in card["fields"])
        self.assertIn("Download authorization: http-403", text)
        self.assertIn("Requested: 2026-12-06 09:00", text)
        self.assertTrue(any(row["href"] == "https://huggingface.co/org/model" for row in card["evidence"]))


    def test_resolver_case_block_names_the_argument_and_resolves_ids(self) -> None:
        case = {
            "key": "tier3:item-07b71b0a52d5:gate-e188b59e9a09",
            "family": "performance_assessment:technical",
            "kind": "tier3",
            "state": "iterating",
            "affected": ["item-07b71b0a52d5"],
            "symptom": "performance_assessment for item-07b71b0a52d5 failed",
            "root_cause": (
                "item-07b71b0a52d5 was fitted before the detector landed, so its "
                "stored tool_call_parser is empty."
            ),
            "changeset": {
                "files": [
                    "autofactory/autofactory/pipeline/fit.py",
                    "autofactory/autofactory/pipeline/preprod.py",
                    "autofactory/tests/test_pipeline.py",
                    "a.py",
                    "b.py",
                    "c.py",
                    "d.py",
                ]
            },
            "iterations": [
                {
                    "n": 11,
                    "resolver_outcome": "verification_mismatch",
                    "verdict": "",
                    "at": "2026-12-12T02:54:16Z",
                },
                {
                    "n": 12,
                    "resolver_outcome": "reviewed_agree",
                    "verdict": "agree",
                    "at": "2026-12-12T05:02:30Z",
                },
                {
                    "n": 13,
                    "resolver_outcome": "paused",
                    "verdict": "",
                    "at": "2026-12-12T08:49:12Z",
                },
                {
                    "n": 14,
                    "resolver_outcome": "review_disagreed",
                    "verdict": "disagree",
                    "at": "2026-12-13T19:42:27Z",
                },
            ],
            "review": {
                "verdict": "disagree",
                "model": "deepseek",
                "reason": "The patch does not entail the next attempt is healed.",
                "disagreements": ["the diff does not test the alternative"],
            },
            "review_model": "deepseek",
        }
        refs = {
            "items": {"item-07b71b0a52d5": "MiniCPM5-15B-A2.5B — 15B/2.5B-active MoE"},
            "gates": {
                "gate-e188b59e9a09": "performance_assessment failed for MiniCPM5-15B-A2.5B"
            },
        }
        rows = cards.resolver_case_rows(case, refs)
        text = json.dumps(rows)
        self.assertIn(
            "Resolver case for MiniCPM5-15B-A2.5B's performance_assessment failure "
            "(tier-3 escalation)",
            text,
        )
        self.assertIn("Root cause", text)
        self.assertIn("disagree", text)
        self.assertIn("the diff does not test the alternative", text)
        self.assertIn(
            "#14 2026-12-13 review disagreed; #13 2026-12-12 paused; "
            "#12 2026-12-12 reviewed agree",
            text,
        )
        self.assertIn("pipeline/fit.py", text)
        self.assertIn("(+1 more)", text)
        self.assertNotIn("item-07b71b0a52d5", text)
        self.assertNotIn("gate-e188b59e9a09", text)
        card = cards.gate_card({**gate("failure_triage"), "resolver": rows})
        self.assertEqual(card["resolver"], rows)

    def test_resolver_case_sentence_falls_back_to_the_raw_id(self) -> None:
        case = {
            "key": "tier3:item-gone:gate-gone",
            "family": "verifying:OOM",
            "kind": "tier3",
            "affected": ["item-gone"],
        }
        self.assertEqual(
            cards.resolver_case_sentence(case, {"items": {}, "gates": {}}),
            "Resolver case for item-gone's verifying failure (tier-3 escalation)",
        )

    def test_no_resolver_case_adds_no_block(self) -> None:
        self.assertEqual(cards.resolver_case_rows({}), [])
        self.assertEqual(cards.gate_card(gate("post_fit"))["resolver"], [])


class OtherCardTests(unittest.TestCase):
    def test_receipt_card_links_artifacts_and_states_verdict(self) -> None:
        card = cards.receipt_card(
            {
                "id": "rcpt-1",
                "item_id": "item-1",
                "recipe_path": "recipes/x.yaml",
                "hosts": ["node-1"],
                "measured": True,
                "boot_verdict": "pass",
                "oom_verdict": "unknown",
                "ttr_s": 90,
                "receipt_dir": "/tmp/receipts/rcpt-1",
            }
        )
        self.assertEqual(card["title"], "Receipt — recipes/x.yaml")
        self.assertEqual(card["status_indicator"], "measured")
        self.assertTrue(any(row["href"] == "/api/receipts/rcpt-1/files" for row in card["evidence"]))
        self.assertEqual(card["estimates"]["time"], "90s time to readiness")

    def test_receipt_card_surfaces_benchmark_timeout_and_cleanup(self) -> None:
        card = cards.receipt_card(
            {
                "id": "rcpt-timeout",
                "item_id": "item-1",
                "recipe_path": "recipes/qwen4/arm.yaml",
                "hosts": ["node-1"],
                "measured": False,
                "boot_verdict": "healthy",
                "oom_verdict": "clean",
                "throughput": {
                    "ok": False,
                    "timed_out": True,
                    "terminal": True,
                    "transport_error": "ssh command timed out after 4800.0s",
                    "remote_cleanup_state": "alive",
                    "remote_cleanup_detail": "pgid=4242 survived TERM and KILL",
                    "detail": "benchmark timeout; remote cleanup alive (unconfirmed)",
                },
            }
        )
        timeout_rows = [row for row in card["summary"] if row["label"] == "Timeout"]
        self.assertEqual(len(timeout_rows), 1)
        text = timeout_rows[0]["text"]
        self.assertIn("timed out", text)
        self.assertIn("ssh command timed out after 4800.0s", text)
        self.assertIn("remote cleanup alive", text)
        self.assertIn("pgid=4242", text)
        field_rows = [row for row in card["fields"] if row["label"] == "Timeout"]
        self.assertEqual(len(field_rows), 1)
        self.assertEqual(field_rows[0]["value"], text)

    def test_shipped_card_prefers_cached_merge_time(self) -> None:
        card = cards.shipped_card(
            {
                "id": "i",
                "title": "Shipped thing",
                "track": "support",
                "stage": "done",
                "status": "done",
                "shipped_at": "2026-12-01T00:00:00Z",
                "spec": {"pr_merged_at": "2026-12-05T12:00:00Z"},
                "pr_url": "https://github.com/example/repo/pull/4",
            }
        )
        self.assertIn("2026-12-05 12:00", card["status_indicator"])
        self.assertIn("PR merge", card["status_indicator"])
        self.assertTrue(any(row["href"].endswith("/pull/4") for row in card["evidence"]))

    def test_technical_card_states_plainly_and_hides_inapplicable_actions(self) -> None:
        payload = gate(
            "failure_triage",
            details={"support_class": "technical", "agent_handling": {"state": "waiting", "tier": 2}},
            support_item={
                "stage": "backlog",
                "status": "queued",
                "retry_count": 2,
                "last_error_sig": "",
            },
        )
        payload["item"].update({"kind": "repin", "track": "production"})
        card = cards.gate_card(payload, "technical")
        # The gate's reason is a labelled detail row, not a prose wall.
        by_label = {row["label"]: row["value"] for row in card["fields"]}
        self.assertIn("recommendation: ship", by_label["Why"])
        self.assertNotIn("=", by_label["Why"])
        self.assertEqual(card["purpose"], "")
        self.assertIn("The factory is handling this failure itself", card["ask"])
        self.assertEqual(card["state_sentence"], "Waiting for the agent's next turn (backlog planning).")
        self.assertEqual(card["last_attempt"], "The agent tried 2 time(s) so far.")
        self.assertEqual(
            [action["id"] for action in card["actions"]],
            ["retry", "clarify", "cancel", "escalate"],
        )
        self.assertNotIn("failure_triage", str(card["fields"]))

        blocked = gate(
            "failure_triage",
            details={
                "support_class": "technical",
                "agent_handling": {"state": "waiting", "tier": 1, "waiting_reason": "no free node"},
            },
            support_item={"stage": "verifying", "status": "blocked", "retry_count": 1},
        )
        blocked_card = cards.gate_card(blocked, "technical")
        self.assertEqual(blocked_card["state_sentence"], "Blocked: no free node.")
        self.assertEqual([action["id"] for action in blocked_card["actions"]], ["retry", "clarify", "cancel", "escalate"])

        escalated = gate(
            "failure_triage",
            status="pending",
            details={"support_class": "technical", "agent_handling": {"state": "escalated", "tier": 3}},
        )
        escalated_card = cards.gate_card(escalated, "technical")
        self.assertEqual(
            escalated_card["state_sentence"],
            "Blocked: the factory will not re-run this turn without a new instruction.",
        )
        self.assertEqual(
            [action["id"] for action in escalated_card["actions"]],
            ["retry", "park", "retire"],
        )
        self.assertEqual(
            cards.gate_card(
                gate("ship_or_retire", details={"recommendation": "ship"})
            )["actions"],
            [],
        )

    def test_support_item_purpose_carries_item_specific_facts_only(self) -> None:
        base = {
            "kind": "model",
            "track": "support",
            "stage": "backlog",
            "status": "queued",
            "retry_count": 0,
            "spec": {"delegation": {"reason": "fallback reason"}},
            "created_at": "2026-12-01T09:00:00Z",
            "updated_at": "2026-12-06T09:00:00Z",
        }
        item_a = {**base, "id": "support-a", "title": "Support for alpha", "model_repo": "org/alpha"}
        item_b = {**base, "id": "support-b", "title": "Support for alpha", "model_repo": "org/beta"}
        gate_a = {
            "id": "gate-a",
            "class": "technical",
            "status": "deferred",
            "state": "waiting",
            "gate_type": "failure_triage",
            "summary": "the alpha download returned 404",
            "support_item_id": "support-a",
            "item": {"title": "alpha release", "model_repo": "org/alpha"},
        }
        gate_b = {
            **gate_a,
            "id": "gate-b",
            "summary": "the beta image failed to boot",
            "support_item_id": "support-b",
            "item": {"title": "beta release", "model_repo": "org/beta"},
        }
        card_a = cards.support_item_card(item_a, gate=gate_a)
        card_b = cards.support_item_card(item_b, gate=gate_b)
        self.assertNotEqual(card_a["purpose"], card_b["purpose"])
        self.assertIn("alpha release", card_a["purpose"])
        self.assertIn("alpha download returned 404", card_a["purpose"])
        self.assertIn("beta image failed to boot", card_b["purpose"])
        self.assertIn("Needs:", card_a["purpose"])
        # A generic line (title plus track words alike) cannot satisfy the contract.
        self.assertNotIn("technical support", card_a["purpose"].lower())
        self.assertNotIn(card_a["title"], card_a["purpose"])
        self.assertNotEqual(card_a["purpose"], card_a["title"])

        queued = cards.support_item_card({**item_a, "status": "blocked", "last_error_sig": "no free node"}, gate=gate_a)
        self.assertEqual(queued["state_sentence"], "Blocked: no free node.")
        self.assertIn('Needs: no free node.', queued["purpose"])

    def test_support_card_derives_the_sentence_from_gates_not_the_raw_status(self) -> None:
        """The live offender: authoring/awaiting_approval with only resolved gates."""
        item = {
            "id": "picom-census-end-early",
            "title": "Picom: re-read DSGB10_END_EARLY at the next tag",
            "track": "support",
            "kind": "model",
            "stage": "authoring",
            "status": "awaiting_approval",
            "retry_count": 1,
            "updated_at": "2026-12-07T15:37:10Z",
        }
        resolved = [
            {
                "id": "gate-resolved-technical",
                "item_id": item["id"],
                "gate_type": "failure_triage",
                "status": "approved",
                "summary": "the factory fixed the download",
                "details": {
                    "support_class": "technical",
                    "agent_handling": {"state": "resolved", "tier": 2},
                },
            },
            {
                "id": "gate-approved-reservation",
                "item_id": item["id"],
                "gate_type": "failure_triage",
                "status": "approved",
                "summary": "Reserve 4 nodes",
                "details": {
                    "support_class": "owner",
                    "boundary": "hardware",
                    "question": "May 4 nodes be reserved?",
                    "reservation": {"node_cost": 4, "tp": 4, "pp": 1},
                    "reservation_hold": {"lease_id": "lease-1", "node_ids": ["n1", "n2", "n3", "n4"]},
                },
            },
            {
                "id": "gate-approved-asset",
                "item_id": item["id"],
                "gate_type": "asset_acquisition",
                "status": "approved",
                "summary": "Acquire the checkpoint",
                "details": {"support_class": "owner", "boundary": "spend"},
            },
        ]
        card = cards.support_item_card(item, gate=resolved[1], gates=resolved)
        self.assertEqual(card["state_sentence"], cards.INCONSISTENT_SENTENCE)
        self.assertEqual(card["alert"], cards.INCONSISTENT_SENTENCE)
        self.assertIn("Blocked", card["status_indicator"])
        self.assertNotIn("Needs your decision", card["state_sentence"])
        self.assertNotIn("Needs your decision", card["purpose"])
        self.assertFalse(
            any("/board/gates/" in str(action.get("endpoint") or "") for action in card["actions"])
        )
        self.assertFalse(
            any("decision" in str(action.get("label") or "").lower() for action in card["actions"])
        )

        # Negative control: one genuinely pending owner gate is still an owner ask.
        pending = {
            "id": "gate-pending-owner",
            "item_id": item["id"],
            "gate_type": "license_unlock",
            "status": "pending",
            "summary": "Accept the license",
            "details": {"support_class": "owner", "question": "Accept the license terms?"},
        }
        owner_card = cards.support_item_card(item, gate=pending, gates=[*resolved, pending])
        self.assertIn("Needs your decision", owner_card["state_sentence"])
        self.assertEqual(owner_card["alert"], "")
        self.assertIn("Waiting on you", owner_card["status_indicator"])

        # A deferred technical gate is the factory's own work, never a repair alert.
        delegated = {
            "id": "gate-deferred-technical",
            "item_id": item["id"],
            "gate_type": "failure_triage",
            "status": "deferred",
            "summary": "the daemon deploy is still rolling",
            "details": {
                "support_class": "technical",
                "agent_handling": {
                    "state": "waiting",
                    "tier": 1,
                    "support_item_id": "item-support-worker",
                },
            },
        }
        factory_card = cards.support_item_card(item, gate=delegated, gates=[delegated])
        self.assertEqual(factory_card["alert"], "")
        self.assertIn("The factory is handling this", factory_card["state_sentence"])
        self.assertNotIn("Needs your decision", factory_card["state_sentence"])

    def test_support_cards_drop_the_stored_delegated_marker(self) -> None:
        item = {
            "id": "item-c",
            "title": "Delegated support: Arm",
            "track": "support",
            "stage": "backlog",
            "status": "queued",
            "spec": {},
        }
        self.assertEqual(cards.support_item_card(item)["title"], "Arm")
        self.assertEqual(cards.item_card(item)["title"], "Arm")
        node = {
            "id": "item-c",
            "kind": "item",
            "title": "Delegated support: Delegated support: Arm",
            "track": "support",
            "stage": "backlog",
            "status": "queued",
        }
        self.assertEqual(cards.graph_node_card(node)["title"], "Arm")

    def test_graph_node_card_and_source_drain_sums(self) -> None:
        node = {
            "id": "item-1",
            "title": "Work item",
            "track": "production",
            "stage": "fit_assessment",
            "status": "queued",
            "readiness": "ready",
            "target_lane": "",
            "priority_tier": 4,
            "weight": 1.5,
            "node_cost": 1,
            "estimate_h": 2,
            "recorded_h": 0.5,
            "recorded_usd": 0.1,
            "critical_path": {"ids": ["a", "b"], "hours": 3},
            "pending_gates": [{"gate_type": "post_fit"}],
        }
        card = cards.graph_node_card(node)
        self.assertEqual(card["title"], "Work item")
        self.assertIn("ready", card["status_indicator"])
        by_label = {row["label"]: row["value"] for row in card["fields"]}
        self.assertEqual(by_label["Weight"], "1.5")
        self.assertEqual(by_label["Estimate"], "2h")
        self.assertIn("2h planned", card["estimates"]["time"])
        self.assertIn("0.1", card["estimates"]["cost"])
        self.assertTrue(any("Pending gates" in note for note in card["notes"]))

        source = cards.source_card(
            {"id": "source:operator", "label": "Operator", "count": 3, "estimate_h": 6, "recorded_h": 1.5, "recorded_usd": 0.3}
        )
        self.assertEqual(source["title"], "Operator · 3")
        self.assertEqual(source["evidence_note"], "Open an item for logs and receipts.")
        self.assertIn("6h", json.dumps(source["fields"]))
        drain = cards.drain_card({"id": "drain:shipped", "label": "Shipped", "count": 2, "window_days": 7, "recorded_usd": 0.2})
        self.assertIn("Shipped", drain["title"])
        self.assertIn("last 7 days", json.dumps(drain["fields"]))


class OperatorCardTests(unittest.TestCase):
    """The operator contract: plain ask, curated rows, tone, honest bars."""

    def test_gate_card_leads_with_ask_and_curated_rows(self) -> None:
        payload = gate(
            "asset_acquisition",
            details={
                "items": [{"kind": "build", "summary": "Build image X for the experiment"}],
                "origin": "support_agent",
                "cost_usd": 0.0,
                "duration_h": 0.0,
                "why": "Approve the exact build this task needs",
                "on_approval": "The build starts and the item resumes.",
                "commit_sha": "deadbeefcafe1234",
                "decision_kind": "spend",
                "merged_needs": [{"items": [{"kind": "build"}]}],
            },
        )
        card = cards.gate_card(payload, "owner")
        self.assertEqual(
            card["ask"], "Approve the build: Build image X for the experiment?"
        )
        self.assertEqual(card["tone"], "awaiting")
        self.assertEqual(card["kicker"], "Needs your decision · build or download")
        by_label = {row["label"]: row["value"] for row in card["fields"]}
        self.assertEqual(by_label["What it covers"], "Build image X for the experiment")
        self.assertEqual(by_label["Requested by"], "a factory support agent")
        self.assertEqual(by_label["Cost"], "No new spending")
        self.assertIn("If you approve", by_label)
        # Nested payloads and internal keys never leak into visible rows.
        for bogus in ("Items 1 · Kind", "Merged needs", "Commit sha", "Decision kind", "Origin"):
            self.assertNotIn(bogus, by_label)
        self.assertNotIn("Items 1", " ".join(f"{k} {v}" for k, v in by_label.items()))

    def test_owner_pending_is_awaiting_and_delegated_is_running(self) -> None:
        pending = cards.gate_card(
            gate("ship_or_retire", details={"recommendation": "ship"})
        )
        self.assertEqual(pending["tone"], "awaiting")
        delegated = cards.gate_card(
            gate(
                "ship_or_retire",
                status="deferred",
                details={
                    "support_class": "owner",
                    "agent_handling": {"state": "active", "tier": 1, "support_item_id": "sup-1"},
                },
            )
        )
        self.assertEqual(delegated["tone"], "running")
        self.assertIn("Nothing right now", delegated["ask"])

    def test_stage_progress_counts_completed_stages_only(self) -> None:
        cases = [
            (("fit_assessment", "queued", "production"), (0, 5, 0)),
            (("performance_assessment", "running", "production"), (2, 5, 40)),
            (("done", "done", "production"), (5, 5, 100)),
            (("verifying", "queued", "support"), (3, 4, 75)),
        ]
        for args, expected in cases:
            with self.subTest(stage=args[0]):
                bar = cards.stage_progress(*args)
                self.assertIsNotNone(bar)
                self.assertEqual((bar["done"], bar["total"], bar["percent"]), expected)
                if expected[0] == expected[1]:
                    self.assertIn(f"All {expected[1]} stages done", bar["label"])
                else:
                    self.assertIn(f"{expected[0]} of", bar["label"])
        self.assertEqual(
            cards.stage_progress("discovery", "queued", "production")["percent"], 0
        )
        self.assertIsNone(cards.stage_progress("unknown_stage", "queued", "production"))

    def test_effort_bar_never_invents_a_percentage(self) -> None:
        self.assertIsNone(cards.effort_progress(None, 2))
        self.assertIsNone(cards.effort_progress(3, 0))
        bar = cards.effort_progress(3.0, 2.779)
        self.assertEqual(bar["percent"], 93)
        self.assertIn("Work used:", bar["label"])
        self.assertEqual(cards.effort_progress(1.0, 5.0)["percent"], 100)

    def test_support_card_carries_tone_kicker_and_bar(self) -> None:
        item = {
            "id": "support-a",
            "title": "Picom follow-up",
            "kind": "repin",
            "track": "support",
            "stage": "authoring",
            "status": "queued",
            "created_at": "2026-12-01T09:00:00Z",
        }
        card = cards.support_item_card(item)
        self.assertEqual(card["kicker"], "Queued for the next turn")
        self.assertEqual(card["tone"], "queued")
        self.assertEqual(card["progress"]["percent"], 50)
        self.assertIn("Nothing from you", card["ask"])
        done = cards.support_item_card({**item, "stage": "done", "status": "done"})
        self.assertEqual(done["tone"], "done")
        self.assertEqual(done["progress"]["percent"], 100)


class MoneyBarTests(unittest.TestCase):
    """The shared money bar: numbers beside the colour, nothing without an envelope."""

    def _assert_numbers(self, bar: dict) -> None:
        self.assertRegex(
            bar["label"],
            r"Money used: \$0\.25 of \$3\.75 · \$3\.50 left · Within budget",
        )
        self.assertEqual(bar["percent"], 7)
        self.assertEqual(bar["tone"], "running")

    def test_bar_names_spent_limit_remaining_and_the_status_word(self) -> None:
        bar = cards.money_progress(3.75, 0.25)
        self.assertIsNotNone(bar)
        self._assert_numbers(bar)
        self.assertEqual(
            (bar["spent"], bar["allowed"], bar["remaining"], bar["over"]),
            (0.25, 3.75, 3.5, 0.0),
        )
        self.assertEqual(bar["status"], "Within budget")

    def test_over_budget_reads_over_and_names_the_overage(self) -> None:
        bar = cards.money_progress(4.0, 5.0)
        self.assertEqual(bar["status"], "Over budget")
        self.assertEqual(bar["tone"], "blocked")
        self.assertEqual(bar["percent"], 100)
        self.assertEqual(bar["over"], 1.0)
        self.assertIn("Money used: $5.00 of $4.00", bar["label"])
        self.assertIn("$0.00 left", bar["label"])
        self.assertIn("over by $1.00", bar["label"])

    def test_no_money_envelope_renders_nothing(self) -> None:
        for budget in (None, 0, 0.0, "", "n/a"):
            with self.subTest(budget=budget):
                self.assertIsNone(cards.money_progress(budget, 1.0))
        self.assertEqual(cards.money_progress(1.0, 1.0)["status"], "At the limit")

    def test_mutation_dropping_the_numbers_fails_the_word_test(self) -> None:
        bar = cards.money_progress(3.75, 0.25)
        mutated = {**bar, "label": "Money used: spent of allowed · remaining · Within budget"}
        with self.assertRaises(AssertionError):
            self._assert_numbers(mutated)

    def _item(self) -> dict:
        return {
            "id": "item-money",
            "title": "Budgeted arm",
            "kind": "model",
            "track": "production",
            "stage": "pre_production",
            "status": "queued",
            "estimate_h": 2.0,
            "recorded_h": 1.0,
        }

    def test_item_and_approval_cards_carry_the_bar_only_with_an_envelope(self) -> None:
        budgeted = cards.item_card(
            self._item(),
            totals={
                "budget_usd": 3.75,
                "recorded_usd": 0.25,
                "recorded_h": 1.0,
                "estimate_h": 2.0,
            },
        )
        self.assertEqual(budgeted["budget"]["status"], "Within budget")
        self.assertIn("$0.25 of $3.75", budgeted["budget"]["label"])
        bare = cards.item_card(self._item(), totals={})
        self.assertIsNone(bare["budget"])

        gate = self.gate
        over = cards.gate_card(gate, "owner")
        self.assertEqual(over["budget"]["status"], "Over budget")
        self.assertIn("over by $1.00", over["budget"]["label"])

        support = cards.support_item_card(
            {**self._item(), "track": "support", "budget_usd": 3.75, "recorded_usd": 0.25}
        )
        self.assertEqual(support["budget"]["status"], "Within budget")

    gate = gate(
        "asset_acquisition",
        details={
            "support_class": "owner",
            "boundary": "spend",
            "items": [{"kind": "build", "summary": "docker build"}],
        },
        budget_usd=4.0,
        recorded_usd=5.0,
    )


class DecisionCardTests(unittest.TestCase):
    """The first screen of a pending decision: what, why, effect, risk, decline."""

    COMMAND = (
        "Execute the approved arm64 image build on a GB10 node (arm64/sm_121a) "
        "from a checkout of the PR #18 head: F=$(bash tools/upgrade-picom.sh "
        "--image picom --print-fingerprint); docker build --platform linux/arm64 "
        '--build-arg BUILD_SHA="$F" --build-arg PICOM_REF=147a984ade12c92a'
    )

    def _build_gate(self, **extra) -> dict:
        payload = gate(
            "asset_acquisition",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "decision_kind": "spend",
                "requires_owner_authority": True,
                "cost_usd": 0.0,
                "duration_h": 0.75,
                "why": f"Approve the exact build this task needs: {self.COMMAND}",
                "question": f"Approve build ({self.COMMAND[:120]}…",
                "on_approval": cards.DEFAULT_ON_APPROVAL,
                "on_decline": cards.DEFAULT_ON_DECLINE,
                "items": [{"kind": "build", "summary": self.COMMAND}],
            },
            reject_retires_item=True,
            age_s=19800,
        )
        payload.update(extra)
        return payload

    def test_decision_rows_answer_what_why_action_risk_decline_in_order(self) -> None:
        rows = cards.decision_rows(self._build_gate())
        self.assertEqual(
            [row["key"] for row in rows],
            ["what", "why", "approve", "risk", "decline", "expiry", "link"],
        )
        by_key = {row["key"]: row["text"] for row in rows}
        # WHAT: the arm and the exact step.
        self.assertIn("arm64 image build on a GB10 node", by_key["what"])
        # WHY: the boundary, naming the concrete step the approval runs.
        self.assertIn("arm64 image build on a GB10 node", by_key["why"])
        self.assertIn("No agent may commit fleet resources on its own", by_key["why"])
        self.assertNotIn("no agent has the authority", by_key["why"])
        # WHAT HAPPENS: the exact command and the cost.
        self.assertIn("docker build --platform linux/arm64", by_key["approve"])
        self.assertIn("no new spending · 0.75 h of fleet time", by_key["approve"])
        self.assertIn("runs the build on a fleet node", by_key["approve"])
        # RISK and DECLINE.
        self.assertIn("A failed build still costs the fleet time", by_key["risk"])
        self.assertIn("rejecting retires the item for good", by_key["decline"])
        # EXPIRY and the one link.
        self.assertIn("No deadline", by_key["expiry"])
        self.assertIn("5.5 h open", by_key["expiry"])
        self.assertEqual(rows[-1]["href"], "/board/items/item-1/detail/")

    def test_card_names_the_concrete_actions_never_a_bare_spend(self) -> None:
        """A failure-triage card with real steps names them; no generic spend ask."""
        payload = gate(
            "failure_triage",
            details={
                "support_class": "owner",
                "state": "escalated",
                "decision_kind": "spend",
                "boundary": "spend",
                "stage": "pre_production",
                "items": [
                    {
                        "kind": "build",
                        "summary": "Dispatch .github/workflows/x4.yml to build and push "
                        "ghcr.io/org/x4:0.33.0 for linux/arm64",
                    },
                    {
                        "kind": "download",
                        "summary": "hf download Org/Model@52f06b0edae6819327cbb34c409afe4ccf9b9a81",
                    },
                ],
                "on_approval": "run the steps",
            },
            state="escalated",
        )
        card = cards.gate_card(payload, "owner")
        self.assertIn("ghcr.io/org/x4:0.33.0", card["ask"])
        self.assertIn("hf download Org/Model@52f06b0e", card["ask"])
        self.assertNotIn("Approve the spend this work needs", card["ask"])
        self.assertNotIn("Approve the spending this task needs", card["ask"])
        rows = cards.decision_rows(payload)
        by_key = {row["key"]: row["text"] for row in rows}
        self.assertIn("ghcr.io/org/x4:0.33.0", by_key["why"])
        self.assertIn("hf download Org/Model@52f06b0e", by_key["why"])
        self.assertNotIn("No agent may commit fleet money", by_key["why"])

    def test_first_screen_has_no_ids_json_or_payload_keys(self) -> None:
        rows = cards.decision_rows(self._build_gate())
        visible = " ".join(row["text"] for row in rows)
        for noise in ("gate-1", "item-1", "{", "}", "decision_kind", "on_approval", "boundary"):
            with self.subTest(noise=noise):
                self.assertNotIn(noise, visible)
        # The item id appears only inside the link's href, never as text.
        self.assertEqual(rows[-1]["href"], "/board/items/item-1/detail/")

    def test_gate_card_exposes_the_block_and_keeps_details_for_the_disclosure(self) -> None:
        payload = self._build_gate()
        card = cards.gate_card(payload, "owner")
        self.assertEqual(card["decision"], cards.decision_rows(payload))
        # Everything else still exists, ready for the collapsed section.
        labels = {row["label"] for row in card["fields"]}
        self.assertIn("What it covers", labels)
        self.assertTrue(card["estimates"]["time"])
        self.assertIn("gate_type", card["raw_json"])

    def test_each_boundary_states_its_own_reason(self) -> None:
        cases = [
            (
                "ship_or_retire",
                {},
                "no ship-or-retire recommendation",
                "Shipping publishes the change to the registry",
            ),
            (
                "license_unlock",
                {"boundary": "licence", "license_name": "custom"},
                "license needs an operator's acceptance",
                "",
            ),
            (
                "failure_triage",
                {"support_class": "owner", "boundary": "external_access"},
                "reaches outside the fleet",
                "",
            ),
            (
                "failure_triage",
                {"support_class": "owner", "boundary": "credentials"},
                "credentials only the operator holds",
                "",
            ),
        ]
        for gate_type, details, why, risk in cases:
            with self.subTest(gate_type=gate_type, boundary=details.get("boundary")):
                payload = gate(gate_type, details=details)
                rows = {row["key"]: row["text"] for row in cards.decision_rows(payload)}
                self.assertIn(why, rows["why"])
                if risk:
                    self.assertTrue(risk in rows["risk"] or risk in rows["decline"], rows)

    def test_recorded_autonomy_skip_reason_explains_an_unclassified_gate(self) -> None:
        payload = gate(
            "failure_triage",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "question": "approve?",
            },
            auto_resolve_skipped=(
                "failure_triage owner boundary carries no explicit on_approval action"
            ),
        )
        rows = {row["key"]: row["text"] for row in cards.decision_rows(payload)}
        self.assertIn("autonomy policy left it for you", rows["why"])
        self.assertIn("no explicit on_approval action", rows["why"])

    def test_merged_needs_list_every_released_command(self) -> None:
        payload = self._build_gate()
        payload["details"]["items"].append(
            {"kind": "download", "summary": "Download the arm64 weights from the Hub"}
        )
        rows = {row["key"]: row["text"] for row in cards.decision_rows(payload)}
        self.assertIn("docker build --platform linux/arm64", rows["approve"])
        self.assertIn("Download the arm64 weights from the Hub", rows["approve"])

    TRACEBACK = (
        "Traceback (most recent call last):\n"
        '  File "/opt/autofactory/runtime.py", line 516, in _run_guarded\n'
        "    result = fn(item)\n"
        "  File \"/opt/autofactory/runtime.py\", line 1577, in handle_preprod\n"
        "    return run_preprod_stage(...)\n"
        "RuntimeError: verifying callback exploded\n"
    )

    def _crash_gate(self, detail: str, **extra) -> dict:
        payload = gate(
            "failure_triage",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "decision_kind": "spend",
                "stage": "verifying",
                "exec_detail": detail,
                "summary": f"verifying failed for Xing: {detail}",
                **extra,
            },
            reject_retires_item=True,
            age_s=7200,
        )
        return payload

    def test_exception_shapes_move_behind_the_disclosure_as_labelled_evidence(self) -> None:
        shapes = (
            self.TRACEBACK,
            "RuntimeError: CUDA out of memory",
            "subprocess.CalledProcessError: Command 'docker build' returned non-zero",
        )
        for detail in shapes:
            with self.subTest(detail=detail.splitlines()[0][:50]):
                payload = self._crash_gate(detail)
                rows = {row["key"]: row["text"] for row in cards.decision_rows(payload)}
                self.assertIn("verification stage crashed with an exception", rows["why"])
                self.assertIn("approving retries it with the same payload", rows["why"])
                self.assertNotIn("Traceback", rows["why"])
                self.assertNotIn("RuntimeError", rows["why"])
                self.assertNotIn("CalledProcessError", rows["why"])
                self.assertIn("retries the verification stage", rows["approve"])
                card = cards.gate_card(payload, "owner")
                labels = [row["label"] for row in card["evidence"]]
                self.assertIn("Exception detail", labels)
                labelled = next(row for row in card["evidence"] if row["label"] == "Exception detail")
                self.assertIn(detail.splitlines()[0][:40], labelled["value"])
                prose = " ".join(block.get("text", "") for block in card["summary"])
                self.assertNotIn("Traceback (most recent call last)", prose)

    def test_exception_shaped_autonomy_skip_reason_is_not_echoed_as_the_why(self) -> None:
        payload = gate(
            "failure_triage",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "question": "approve?",
            },
            auto_resolve_skipped=self.TRACEBACK,
        )
        rows = {row["key"]: row["text"] for row in cards.decision_rows(payload)}
        self.assertIn("The factory hit an exception and needs your decision", rows["why"])
        self.assertNotIn("Traceback", rows["why"])

    def test_human_readable_detail_keeps_the_boundary_why(self) -> None:
        payload = self._crash_gate("the callback timed out waiting for node-31")
        rows = {row["key"]: row["text"] for row in cards.decision_rows(payload)}
        self.assertIn("No agent may commit fleet money", rows["why"])
        card = cards.gate_card(payload, "owner")
        self.assertNotIn("Exception detail", [row["label"] for row in card["evidence"]])

    def test_handled_and_technical_gates_get_no_decision_block(self) -> None:
        delegated = gate(
            "ship_or_retire",
            status="deferred",
            details={
                "support_class": "owner",
                "agent_handling": {"state": "active", "tier": 1, "support_item_id": "sup-1"},
            },
        )
        self.assertEqual(cards.decision_rows(delegated), [])
        self.assertEqual(cards.gate_card(delegated, "owner")["decision"], [])
        technical = gate("failure_triage", details={"support_class": "technical"})
        self.assertEqual(cards.decision_rows(technical), [])
        self.assertEqual(cards.gate_card(technical)["decision"], [])


class StoryCardTests(unittest.TestCase):
    """Owner cards lead with the plain-language story; technical cards never wait."""

    def test_owner_card_shows_the_story_first(self) -> None:
        story = (
            "The arm used more of its item budget than allowed. "
            "Two turns ran without finishing. "
            "Approve the bounded extension or decline."
        )
        payload = gate(
            "failure_triage",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "question": "Approve the bounded extension?",
                "story": story,
            },
        )
        card = cards.gate_card(payload, "owner")
        by_label = {row["label"]: row["value"] for row in card["fields"]}
        self.assertEqual(by_label["Why"], story)
        for forbidden in ("{", "Traceback", "sqlite3"):
            self.assertNotIn(forbidden, by_label["Why"])

    def test_technical_tier3_card_is_absent_from_the_owner_waiting_set(self) -> None:
        technical = gate(
            "failure_triage",
            details={
                "support_class": "technical",
                "agent_handling": {"state": "escalated", "tier": 3},
                "question": "why did it fail?",
            },
        )
        # The waiting bucket requires both an owner classification and an
        # actionable owner gate; a technical tier-3 card has neither.
        self.assertEqual(cards._classification(technical, None), "technical")
        self.assertEqual(
            [row["gate"] for row in [{"gate": technical}]
             if cards._classification(technical, None) == "owner"], []
        )
        self.assertIsNotNone(cards.gate_card(technical))


class RepinDecisionTextTests(unittest.TestCase):
    """A re-pin card names why: its trigger and delta, or the security ask."""

    def test_a_repin_ship_why_names_the_trigger_and_delta(self) -> None:
        from autofactory.webdjango import cards

        details = {
            "recommendation": "ship",
            "repin": {
                "trigger": {"kind": "improvement", "ref": "r"},
                "outcome": {"verdict": "ship", "metric": "performance", "cell": 1,
                            "delta_pct": 6.6},
            },
        }
        why = cards._decision_why("ship_or_retire", details, "")
        self.assertIn("improvement", why)
        self.assertIn("+6.60% at c1", why)
        # Negative control: the generic sentence names no fabricated evidence.
        generic = cards._decision_why("ship_or_retire", {"recommendation": "ship"}, "")
        self.assertNotIn("trigger", generic)
        self.assertNotIn("6.60", generic)

    def test_the_authorization_card_names_cve_score_and_recipe(self) -> None:
        from autofactory.webdjango import cards

        details = {
            "boundary": "security", "decision_kind": "boot",
            "cves": ["CVE-2024-1111"], "max_cvss": 9.8,
            "recipe_path": "recipes/x/a.yaml",
        }
        why = cards._decision_why("failure_triage", details, "")
        what = cards._decision_what("failure_triage", details, "ask")
        for text in (why, what):
            self.assertIn("CVE-2024-1111", text)
            self.assertIn("9.8", text)
            self.assertIn("recipes/x/a.yaml", text)

    def test_retest_verb_has_its_own_sentences(self) -> None:
        from autofactory.webdjango import cards

        details = {"recommendation": "retest"}
        self.assertIn("retest", cards._decision_why("ship_or_retire", details, ""))
        self.assertIn("performance assessment", cards._decision_approve("ship_or_retire", details, "x"))
        self.assertIn("skip", cards._decision_decline("ship_or_retire", details, False))


if __name__ == "__main__":
    unittest.main()

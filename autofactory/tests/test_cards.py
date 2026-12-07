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
        self.assertEqual(card["title"], "Ship or retire — Qwen4-35B")
        self.assertNotIn("=", card["title"])
        self.assertNotIn("recommendation", card["title"].lower())
        by_label = {row["label"]: row["value"] for row in card["fields"]}
        self.assertEqual(by_label["Recommendation"], "ship")
        self.assertEqual(by_label["Item"], "Qwen4-35B")
        self.assertIn("recommendation=ship", card["summary"][0]["text"])

    def test_owner_and_technical_why_and_status(self) -> None:
        owner = cards.gate_card(gate("post_fit"))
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
        self.assertEqual(card["title"], "Technical support — Qwen4-35B")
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
        self.assertIn("The originating task is “Qwen4-35B”", card["purpose"])
        self.assertIn("recommendation: ship", card["purpose"])
        self.assertIn("Needs:", card["purpose"])
        self.assertNotIn("=", card["purpose"])
        self.assertNotIn("technical support", card["purpose"])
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
        self.assertEqual(cards.gate_card(gate("post_fit"))["actions"], [])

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
            "summary": "Accept the licence",
            "details": {"support_class": "owner", "question": "Accept the licence terms?"},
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


if __name__ == "__main__":
    unittest.main()

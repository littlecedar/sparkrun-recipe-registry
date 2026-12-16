"""Per-gate-type owner autonomy: switch file, resolver decisions, API, tick wiring."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from autofactory import gates
from autofactory.api import FactoryAPI
from autofactory.autonomy import (
    DECISION_CLASSES,
    POLICY_GATE_TYPES,
    RISK_LEVELS,
    AutonomyError,
    AutonomyStore,
    GatePolicySnapshot,
    decision_class,
    default_decision_classes,
    gate_decision,
    overview,
    parse_autonomy,
    resolve_owner_gates,
)
from autofactory.db import FactoryDB
from autofactory.models import (
    Gate,
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    Stage,
    Track,
)
from autofactory.scheduler import REQUIRED_PIPELINE_STAGES, FactoryScheduler


def _item(
    db: FactoryDB,
    title: str,
    stage: Stage,
    status: ItemStatus = ItemStatus.QUEUED,
    track: Track = Track.PRODUCTION,
):
    return db.create_item(
        kind=ItemKind.MODEL,
        title=title,
        stage=stage,
        status=status,
        track=track,
    )


class AutonomyStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "gate-autonomy.json"

    def tearDown(self) -> None:
        self._td.cleanup()

    def _store(self, **defaults: bool) -> AutonomyStore:
        return AutonomyStore(self.path, defaults=defaults or None)

    def test_missing_file_means_every_type_defaults_on(self) -> None:
        store = self._store()
        self.assertEqual(store.resolve(), {t: True for t in POLICY_GATE_TYPES})
        self.assertEqual(store.report()["file"], str(self.path))
        self.assertIsNone(store.file_error())
        self.assertFalse(self.path.exists())

    def test_config_default_can_turn_one_type_off_before_any_file(self) -> None:
        store = AutonomyStore(self.path, defaults={"failure_triage": False})
        resolved = store.resolve()
        self.assertFalse(resolved["failure_triage"])
        self.assertTrue(resolved["post_fit"])

    def test_file_overlay_wins_and_missing_entries_fall_back_to_defaults(self) -> None:
        self.path.write_text(
            '{"auto_approve": {"ship_or_retire": false}}', encoding="utf-8"
        )
        resolved = self._store().resolve()
        self.assertFalse(resolved["ship_or_retire"])
        self.assertTrue(resolved["post_fit"])

    def test_update_persists_one_switch_and_applies_without_a_new_store(self) -> None:
        store = self._store()
        store.update("post_fit", False)
        self.assertEqual(
            json.loads(self.path.read_text()), {"auto_approve": {"post_fit": False}}
        )
        store.update("failure_triage", False)
        self.assertEqual(
            json.loads(self.path.read_text()),
            {"auto_approve": {"failure_triage": False, "post_fit": False}},
        )
        self.assertFalse(store.resolve()["post_fit"])
        self.assertFalse(store.resolve()["failure_triage"])
        self.assertTrue(store.resolve()["license_unlock"])

    def test_malformed_file_keeps_last_good_policy_and_refuses_a_write(self) -> None:
        store = self._store()
        store.update("post_fit", False)
        self.path.write_text('{"auto_approve": {"post_fit": tru', encoding="utf-8")
        self.assertFalse(store.resolve()["post_fit"])
        self.assertIn("gate-autonomy.json", store.file_error() or "")
        with self.assertRaises(AutonomyError):
            store.update("license_unlock", False)
        # The broken file is left for the operator, never silently replaced.
        self.assertNotIn('"license_unlock"', self.path.read_text())

    def test_invalid_documents_are_rejected_whole(self) -> None:
        with self.assertRaises(AutonomyError):
            parse_autonomy([])
        with self.assertRaises(AutonomyError):
            parse_autonomy({"auto_approve": [], "extra": 1})
        with self.assertRaises(AutonomyError):
            parse_autonomy({"auto_approve": {"unknown_exception": True}})
        with self.assertRaises(AutonomyError):
            parse_autonomy({"auto_approve": {"post_fit": "true"}})
        with self.assertRaises(AutonomyError):
            parse_autonomy({"auto_approve": {"post_fit": 1}})
        with self.assertRaises(AutonomyError):
            parse_autonomy({"bogus": {}})
        with self.assertRaises(AutonomyError):
            parse_autonomy({"pr_merge": "off"})
        store = self._store()
        with self.assertRaises(AutonomyError):
            store.update("unknown_exception", True)
        with self.assertRaises(AutonomyError):
            store.update("post_fit", "no")

    def test_an_unknown_class_key_is_kept_ignored_and_surfaced(self) -> None:
        # The live incident: a newer build's key landed in an older daemon's
        # file and the whole document was rejected, silently.
        self.path.write_text(
            json.dumps(
                {
                    "auto_approve": {"post_fit": False},
                    "decision_classes": {"licence": True, "quantum_class": True},
                }
            ),
            encoding="utf-8",
        )
        store = self._store()
        with self.assertLogs("autofactory.autonomy", level="WARNING") as caught:
            classes = store.resolve_classes()
        self.assertTrue(classes["licence"])
        self.assertIsNone(store.file_error())
        report = store.report()
        self.assertEqual(report["ignored_keys"], ["quantum_class"])
        self.assertTrue(report["decision_classes"]["licence"])
        self.assertFalse(report["auto_approve"]["post_fit"])
        self.assertEqual(len(caught.records), 1)
        self.assertIn("quantum_class", caught.records[0].getMessage())
        self.assertIn("upgrade the daemon", caught.records[0].getMessage())

    def test_a_later_read_does_not_relog_the_ignored_key(self) -> None:
        self.path.write_text(
            json.dumps({"decision_classes": {"quantum_class": True}}), encoding="utf-8"
        )
        store = self._store()
        with self.assertLogs("autofactory.autonomy", level="WARNING"):
            store.resolve_classes()
        with self.assertNoLogs("autofactory.autonomy", level="WARNING"):
            for _ in range(5):
                store.report()
            store.resolve()
            store.resolve_classes()

    def test_a_known_only_document_has_no_ignored_keys(self) -> None:
        self.path.write_text(
            json.dumps({"decision_classes": {"licence": True}}), encoding="utf-8"
        )
        store = self._store()
        self.assertEqual(store.report()["ignored_keys"], [])
        self.assertTrue(store.report()["decision_classes"]["licence"])

    def test_toggling_keeps_the_unknown_key_in_the_file(self) -> None:
        self.path.write_text(
            json.dumps({"decision_classes": {"quantum_class": True}}), encoding="utf-8"
        )
        store = self._store()
        store.update_class("licence", True)
        written = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(
            written["decision_classes"], {"licence": True, "quantum_class": True}
        )
        self.assertEqual(store.report()["ignored_keys"], ["quantum_class"])

    def test_a_known_key_with_a_bad_value_still_rejects_the_file(self) -> None:
        self.path.write_text(
            json.dumps({"decision_classes": {"licence": "yes"}}), encoding="utf-8"
        )
        store = self._store()
        self.assertFalse(store.resolve_classes()["licence"])
        self.assertIn("licence", store.file_error() or "")
        with self.assertRaises(AutonomyError):
            store.update_class("post_fit", False)

    def test_pr_merge_switch_defaults_on_and_survives_a_gate_flip(self) -> None:
        store = self._store()
        self.assertTrue(store.pr_merge())
        self.assertTrue(store.report()["pr_merge"])
        store.update("post_fit", False)
        store.update_pr_merge(False)
        self.assertFalse(store.pr_merge())
        self.assertEqual(
            json.loads(self.path.read_text()),
            {"auto_approve": {"post_fit": False}, "pr_merge": False},
        )
        store.update("license_unlock", True)
        self.assertEqual(
            json.loads(self.path.read_text()),
            {
                "auto_approve": {"license_unlock": True, "post_fit": False},
                "pr_merge": False,
            },
        )
        self.assertFalse(store.pr_merge())
        # A fresh store reads the persisted merge switch too.
        self.assertFalse(self._store().pr_merge())

    def test_malformed_pr_merge_value_keeps_the_last_good_policy(self) -> None:
        store = self._store()
        store.update_pr_merge(False)
        self.path.write_text('{"pr_merge": "off"}', encoding="utf-8")
        self.assertFalse(store.pr_merge())
        self.assertIn("pr_merge", store.file_error() or "")
        with self.assertRaises(AutonomyError):
            store.update_pr_merge(True)


class ResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.path = Path(self._td.name) / "gate-autonomy.json"
        self.store = AutonomyStore(self.path)
        self.policy = self.store.resolve()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _pass(self, policy: dict[str, bool] | None = None) -> dict:
        return resolve_owner_gates(self.db, policy or self.store.resolve())

    def _owner_events(self, gate_id: str) -> list[str]:
        return [
            event.event_type
            for event in self.db.list_recent_events(
                entity_type="gate", entity_id=gate_id
            )
        ]

    def test_owner_gate_approves_with_the_manual_transition_and_audit(self) -> None:
        item = _item(self.db, "Fit ok", Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "approve spend",
            details={"boundary": "spend", "question": "approve?"},
            pause_item=True,
        )
        report = self._pass()
        self.assertEqual([row["gate_id"] for row in report["resolved"]], [gate.id])
        resolved = self.db.get_gate(gate.id)
        self.assertIs(resolved.status, GateStatus.APPROVED)
        self.assertEqual(resolved.resolved_by, "policy")
        self.assertEqual(resolved.decision_note, "auto-approved by gate autonomy policy")
        updated = self.db.get_item(item.id)
        self.assertIs(updated.stage, Stage.PRE_PRODUCTION)
        self.assertIs(updated.status, ItemStatus.QUEUED)
        self.assertEqual(
            self._owner_events(gate.id),
            ["gate.opened", "gate.resolved", "gate.auto_resolved"],
        )
        auto = [
            e
            for e in self.db.list_recent_events(entity_type="gate", entity_id=gate.id)
            if e.event_type == "gate.auto_resolved"
        ][0]
        self.assertEqual(auto.actor, "policy")
        self.assertEqual(auto.payload["gate_id"], gate.id)
        self.assertEqual(auto.payload["gate_type"], "asset_acquisition")
        self.assertEqual(auto.payload["decision"], "approved")
        self.assertEqual(auto.payload["policy"], {"auto_approve": True, "details": {}})

    def test_license_unlock_and_owner_asset_acquisition_approve(self) -> None:
        licensed = _item(self.db, "License", Stage.FIT_ASSESSMENT)
        licence_gate = self.db.open_gate(
            licensed.id,
            GateType.LICENSE_UNLOCK,
            "accept terms",
            details={"question": "accept?"},
            pause_item=True,
        )
        asset = _item(self.db, "Assets", Stage.PRE_PRODUCTION)
        asset_gate = self.db.open_gate(
            asset.id,
            GateType.ASSET_ACQUISITION,
            "download weights",
            details={"support_class": "owner", "boundary": "spend", "question": "ok?"},
            pause_item=True,
        )
        report = self._pass()
        self.assertEqual(
            {row["gate_id"] for row in report["resolved"]},
            {licence_gate.id, asset_gate.id},
        )
        for gate_id, item_id, stage in (
            (licence_gate.id, licensed.id, Stage.FIT_ASSESSMENT),
            (asset_gate.id, asset.id, Stage.PRE_PRODUCTION),
        ):
            self.assertIs(self.db.get_gate(gate_id).status, GateStatus.APPROVED)
            row = self.db.get_item(item_id)
            self.assertIs(row.status, ItemStatus.QUEUED)
            self.assertIs(row.stage, stage)

    def test_support_build_gate_resumes_under_autonomy(self) -> None:
        """A support item's build gate no longer loops: autonomy executes and resumes it."""
        item = _item(
            self.db,
            "Executable build",
            Stage.AUTHORING,
            status=ItemStatus.AWAITING_APPROVAL,
            track=Track.SUPPORT,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "build the fork image",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "requires_owner_authority": True,
                "question": "Approve build (build the fork image)?",
                "requirements": [{"kind": "build", "summary": "build the fork image"}],
            },
            pause_item=True,
        )
        report = self._pass()
        self.assertEqual([row["gate_id"] for row in report["resolved"]], [gate.id])
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(
            self._owner_events(gate.id),
            ["gate.opened", "gate.resolved", "gate.auto_resolved"],
        )
        # Idempotent: the resolved gate is never re-resolved.
        self.assertEqual(self._pass()["resolved"], [])

    def test_asset_gate_with_a_container_build_requirement_auto_approves(self) -> None:
        # Builds are executable, so the gate is no longer a manual hold.
        item = _item(self.db, "Container build", Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "arm64 build",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "needs_container_build": True,
                "requirements": [
                    {
                        "kind": "build",
                        "package": "littlecedar-vllm",
                        "dockerfile": "recipes/explore/Dockerfile.kolibri-1.1-vllm",
                        "tag": "kolibri11-0.33.0-aa2.0.0-sm121",
                    }
                ],
                "question": "build?",
            },
            pause_item=True,
        )
        report = self._pass()
        self.assertEqual([row["gate_id"] for row in report["resolved"]], [gate.id])
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.QUEUED)

    def test_asset_gate_with_access_credentials_or_licence_stays_owner_held(self) -> None:
        for requirement in (
            {"kind": "access", "summary": "a Hugging Face org token"},
            {"kind": "credentials", "summary": "an NGC API key"},
            {"kind": "licence", "summary": "a commercial license"},
        ):
            with self.subTest(kind=requirement["kind"]):
                item = _item(self.db, f"Owner-held {requirement['kind']}", Stage.PRE_PRODUCTION)
                gate = self.db.open_gate(
                    item.id,
                    GateType.ASSET_ACQUISITION,
                    "owner-held asset",
                    details={
                        "support_class": "owner",
                        "boundary": "spend",
                        "requires_owner_authority": True,
                        "requirements": [requirement],
                        "question": "grant?",
                    },
                    pause_item=False,
                )
                report = self._pass()
                self.assertNotIn(gate.id, [row["gate_id"] for row in report["resolved"]])
                self.assertIn(gate.id, [row["gate_id"] for row in report["skipped"]])
                self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)
                # A later pass must not resolve it either.
                self.assertNotIn(gate.id, [row["gate_id"] for row in self._pass()["resolved"]])
                self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)

    def test_asset_gate_with_an_owner_held_boundary_stays_pending(self) -> None:
        item = _item(self.db, "Credential boundary", Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "credential",
            details={
                "support_class": "owner",
                "boundary": "credential",
                "requirements": [],
                "question": "grant?",
            },
            pause_item=False,
        )
        report = self._pass()
        self.assertEqual(report["resolved"], [])
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)

    def test_asset_gate_with_only_a_download_still_auto_approves(self) -> None:
        item = _item(self.db, "Download only", Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "download weights",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "question": "download?",
                "requirements": [
                    {"kind": "download", "summary": "pull the 41 GiB checkpoint"}
                ],
            },
            pause_item=True,
        )
        report = self._pass()
        self.assertEqual([row["gate_id"] for row in report["resolved"]], [gate.id])
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.QUEUED)

    def test_owner_boundary_failure_triage_with_action_approves(self) -> None:
        item = _item(
            self.db,
            "Cutover decision",
            Stage.AUTHORING,
            status=ItemStatus.AWAITING_APPROVAL,
            track=Track.SUPPORT,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "approve the cutover call",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "requires_owner_authority": True,
                "question": "approve?",
                "on_approval": "download the checkpoint, then resume authoring",
            },
            pause_item=False,
        )
        report = self._pass()
        self.assertEqual([row["gate_id"] for row in report["resolved"]], [gate.id])
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.QUEUED)

    def test_owner_spend_triage_answer_stays_pending_under_autonomy(self) -> None:
        """A spend/external answer is the operator's; autonomy never fabricates it.

        The picom-census-end-early loop re-asked the same owner spend question
        after policy auto-approved three such gates in 30 minutes.
        """
        spend = _item(
            self.db,
            "Spend answer",
            Stage.AUTHORING,
            status=ItemStatus.AWAITING_APPROVAL,
            track=Track.SUPPORT,
        )
        spend_gate = self.db.open_gate(
            spend.id,
            GateType.FAILURE_TRIAGE,
            "Owner (spend) for the arm64 build",
            details={
                "boundary": "spend",
                "decision_kind": "spend",
                "requires_owner_authority": True,
                "question": "approve the spend?",
                "on_approval": "record the decision and resume",
            },
            pause_item=False,
        )
        external = _item(
            self.db,
            "External answer",
            Stage.AUTHORING,
            status=ItemStatus.AWAITING_APPROVAL,
            track=Track.SUPPORT,
        )
        external_gate = self.db.open_gate(
            external.id,
            GateType.FAILURE_TRIAGE,
            "Fetch an upstream token",
            details={
                "boundary": "external_access",
                "decision_kind": "external_access",
                "requires_owner_authority": True,
                "question": "grant access?",
                "on_approval": "use the token and resume",
            },
            pause_item=False,
        )
        report = self._pass()
        self.assertEqual(report["resolved"], [])
        self.assertEqual(
            {row["gate_id"] for row in report["skipped"]},
            {spend_gate.id, external_gate.id},
        )
        for gate_id, item_id in (
            (spend_gate.id, spend.id),
            (external_gate.id, external.id),
        ):
            self.assertIs(self.db.get_gate(gate_id).status, GateStatus.PENDING)
            self.assertIs(self.db.get_item(item_id).status, ItemStatus.AWAITING_APPROVAL)
            self.assertEqual(
                self._owner_events(gate_id),
                ["gate.opened", "gate.auto_resolve_skipped"],
            )
        # Idempotent: a second pass neither resolves the gate nor re-asks it.
        self._pass()
        for gate_id in (spend_gate.id, external_gate.id):
            self.assertEqual(
                self._owner_events(gate_id),
                ["gate.opened", "gate.auto_resolve_skipped"],
            )
            self.assertIs(self.db.get_gate(gate_id).status, GateStatus.PENDING)

    def test_ship_and_retire_follow_the_gate_recommendation(self) -> None:
        for recommendation, expected_status in (
            ("ship", ItemStatus.QUEUED),
            ("retire", ItemStatus.QUEUED),
        ):
            with self.subTest(recommendation=recommendation):
                item = _item(
                    self.db, f"Inclusion {recommendation}", Stage.INCLUSION_ASSESSMENT
                )
                gate = self.db.open_gate(
                    item.id,
                    GateType.SHIP_OR_RETIRE,
                    recommendation,
                    details={"recommendation": recommendation},
                    pause_item=True,
                )
                report = self._pass()
                self.assertEqual(
                    [row["gate_id"] for row in report["resolved"]], [gate.id]
                )
                resolved = self.db.get_gate(gate.id)
                self.assertIs(resolved.status, GateStatus.APPROVED)
                self.assertEqual(resolved.details["recommendation"], recommendation)
                row = self.db.get_item(item.id)
                self.assertIs(row.status, expected_status)
                self.assertIs(row.stage, Stage.INCLUSION_ASSESSMENT)

    def test_ship_without_recommendation_stays_pending_with_one_skip_event(self) -> None:
        item = _item(self.db, "Retest", Stage.INCLUSION_ASSESSMENT)
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "retest",
            details={"recommendation": "retest"},
            pause_item=False,
        )
        first = self._pass()
        self.assertEqual(first["resolved"], [])
        self.assertEqual([row["gate_id"] for row in first["skipped"]], [gate.id])
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        self.assertEqual(
            self._owner_events(gate.id), ["gate.opened", "gate.auto_resolve_skipped"]
        )
        self._pass()
        # A stuck gate warns once; the second pass adds no event.
        self.assertEqual(
            self._owner_events(gate.id), ["gate.opened", "gate.auto_resolve_skipped"]
        )

        bare = _item(self.db, "No recommendation", Stage.INCLUSION_ASSESSMENT)
        bare_gate = self.db.open_gate(
            bare.id, GateType.SHIP_OR_RETIRE, "no rec", pause_item=False
        )
        report = self._pass()
        self.assertIn(
            bare_gate.id, [row["gate_id"] for row in report["skipped"]]
        )
        self.assertIs(self.db.get_gate(bare_gate.id).status, GateStatus.PENDING)

    def test_boundary_failure_triage_without_action_stays_pending(self) -> None:
        item = _item(
            self.db,
            "Vague boundary",
            Stage.AUTHORING,
            status=ItemStatus.AWAITING_APPROVAL,
            track=Track.SUPPORT,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "spend?",
            details={
                "boundary": "spend",
                "requires_owner_authority": True,
                "question": "approve?",
            },
            pause_item=False,
        )
        report = self._pass()
        self.assertEqual(report["resolved"], [])
        self.assertEqual([row["gate_id"] for row in report["skipped"]], [gate.id])
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)

    def test_a_switched_off_type_stays_pending_until_the_switch_is_flipped(self) -> None:
        item = _item(self.db, "Switch", Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "approve spend",
            details={"boundary": "spend", "question": "approve?"},
            pause_item=True,
        )
        self.store.update("asset_acquisition", False)
        report = self._pass()
        self.assertEqual(report["resolved"], [])
        self.assertEqual(report["skipped"], [])
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        self.assertNotIn("gate.auto_resolve_skipped", self._owner_events(gate.id))

        self.store.update("asset_acquisition", True)
        report = self._pass()
        self.assertEqual([row["gate_id"] for row in report["resolved"]], [gate.id])
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)

    def test_technical_deferred_and_unlisted_gates_are_never_touched(self) -> None:
        technical = _item(self.db, "Technical", Stage.PRE_PRODUCTION)
        deferred = gates.open_technical_gate(
            self.db,
            technical,
            GateType.ASSET_ACQUISITION,
            "delegated assets",
            actor="test",
        )
        stamped = _item(self.db, "Stamped technical", Stage.FIT_ASSESSMENT)
        stamped_gate = self.db.open_gate(
            stamped.id,
            GateType.POST_FIT,
            "not owner",
            details={"support_class": "technical"},
            pause_item=False,
        )
        support = _item(
            self.db,
            "Support failure",
            Stage.AUTHORING,
            status=ItemStatus.RUNNING,
            track=Track.SUPPORT,
        )
        support_gate = gates.open_technical_gate(
            self.db, support, GateType.FAILURE_TRIAGE, "own failure", actor="test"
        )
        crash = _item(self.db, "Crash", Stage.FIT_ASSESSMENT)
        crash_gate = self.db.open_gate(
            crash.id, GateType.UNKNOWN_EXCEPTION, "boom", pause_item=False
        )
        report = self._pass()
        self.assertEqual(report["resolved"], [])
        self.assertEqual(report["skipped"], [])
        self.assertIs(self.db.get_gate(deferred.id).status, GateStatus.DEFERRED)
        self.assertIs(self.db.get_gate(stamped_gate.id).status, GateStatus.PENDING)
        routed = self.db.get_gate(support_gate.id)
        self.assertIs(routed.status, GateStatus.DEFERRED)
        self.assertTrue(gates.support_item_id(routed))
        self.assertIsNotNone(self.db.get_item(gates.support_item_id(routed)))
        self.assertIs(self.db.get_gate(crash_gate.id).status, GateStatus.PENDING)

    def test_discovery_candidates_and_deferred_owner_gates_are_untouched(self) -> None:
        candidate = _item(
            self.db, "Candidate", Stage.INTAKE_NEW, track=Track.DISCOVERY
        )
        report = self._pass()
        self.assertEqual(report, {"resolved": [], "skipped": [], "raced": []})
        row = self.db.get_item(candidate.id)
        self.assertIs(row.stage, Stage.INTAKE_NEW)
        self.assertIs(row.status, ItemStatus.QUEUED)

        delegated = _item(self.db, "Deferred", Stage.FIT_ASSESSMENT)
        gate = self.db.open_gate(
            delegated.id,
            GateType.POST_FIT,
            "in delegation",
            initial_status=GateStatus.DEFERRED,
            pause_item=False,
        )
        self.assertEqual(self._pass()["resolved"], [])
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.DEFERRED)

    def test_second_pass_is_idempotent_and_a_manual_decision_wins_the_race(self) -> None:
        item = _item(self.db, "Idempotent", Stage.FIT_ASSESSMENT)
        gate = self.db.open_gate(item.id, GateType.POST_FIT, "fit ok", pause_item=True)
        self._pass()
        events_before = self.db.list_recent_events(entity_type="gate", entity_id=gate.id)
        second = self._pass()
        self.assertEqual(second, {"resolved": [], "skipped": [], "raced": []})
        self.assertEqual(
            len(self.db.list_recent_events(entity_type="gate", entity_id=gate.id)),
            len(events_before),
        )

        raced_item = _item(self.db, "Raced", Stage.FIT_ASSESSMENT)
        raced_gate = self.db.open_gate(
            raced_item.id, GateType.POST_FIT, "fit ok", pause_item=True
        )
        stage, status = gates.default_transition(GateType.POST_FIT, GateStatus.APPROVED)
        self.db.resolve_gate(
            raced_gate.id,
            GateStatus.APPROVED,
            actor="operator",
            next_item_stage=stage,
            next_item_status=status,
        )
        report = self._pass()
        self.assertEqual(report["resolved"], [])
        self.assertNotIn("gate.auto_resolved", self._owner_events(raced_gate.id))
        self.assertEqual(self.db.get_gate(raced_gate.id).resolved_by, "operator")


class ConcurrentResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.policy = {t: True for t in POLICY_GATE_TYPES}

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_two_resolvers_resolve_a_gate_exactly_once(self) -> None:
        import threading

        item = _item(self.db, "Concurrent", Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "approve spend",
            details={"boundary": "spend", "question": "approve?"},
            pause_item=True,
        )
        barrier = threading.Barrier(2)
        reports: list[dict] = []
        errors: list[BaseException] = []

        def run() -> None:
            try:
                barrier.wait()
                reports.append(resolve_owner_gates(self.db, self.policy))
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)
        events = self.db.list_recent_events(entity_type="gate", entity_id=gate.id)
        self.assertEqual(
            [e.event_type for e in events].count("gate.resolved"), 1
        )
        self.assertEqual(
            [e.event_type for e in events].count("gate.auto_resolved"), 1
        )
        self.assertEqual(sum(len(report["resolved"]) for report in reports), 1)
        self.assertIs(self.db.get_item(item.id).stage, Stage.PRE_PRODUCTION)


class SchedulerAutonomyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.path = Path(self._td.name) / "gate-autonomy.json"
        self.store = AutonomyStore(self.path)

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_tick_resolves_before_dispatch_and_skips_without_a_store(self) -> None:
        item = _item(self.db, "Dispatch me", Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "approve spend",
            details={"boundary": "spend", "question": "approve?"},
            pause_item=True,
        )
        dispatched: list[str] = []
        plain = FactoryScheduler(
            self.db,
            stage_handlers={Stage.PRE_PRODUCTION: lambda row: dispatched.append(row.id)},
        )
        report = plain.tick(max_dispatches=4)
        self.assertEqual(report.dispatched, ())
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)

        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={Stage.PRE_PRODUCTION: lambda row: dispatched.append(row.id)},
            autonomy_store=self.store,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(report.dispatched, (item.id,))
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)
        self.assertEqual(dispatched, [item.id])

    def test_tick_respects_a_switched_off_type(self) -> None:
        item = _item(self.db, "Hold me", Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "approve spend",
            details={"boundary": "spend", "question": "approve?"},
            pause_item=True,
        )
        self.store.update("asset_acquisition", False)
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={Stage.PRE_PRODUCTION: lambda row: None},
            autonomy_store=self.store,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(report.dispatched, ())
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)

    def test_paused_tick_resolves_a_gate_the_table_approves_and_dispatches_nothing(
        self,
    ) -> None:
        """The resolver runs while paused; it decides with the same table and launches nothing."""
        item = _item(self.db, "Fit ok", Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "approve spend",
            details={"boundary": "spend", "question": "approve?"},
            pause_item=True,
        )
        held = _item(self.db, "Held", Stage.PRE_PRODUCTION)
        dispatched: list[str] = []
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={
                stage: (lambda row: dispatched.append(row.id))
                for stage in REQUIRED_PIPELINE_STAGES
            },
            initially_paused=True,
            autonomy_store=self.store,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertTrue(report.paused)
        self.assertEqual(report.dispatched, ())
        self.assertEqual(dispatched, [])
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertIs(self.db.get_item(held.id).status, ItemStatus.QUEUED)

    def test_paused_tick_still_refuses_a_gate_the_table_holds(self) -> None:
        """The paused resolver cannot resolve anything the table refuses."""
        item = _item(self.db, "Credential", Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "owner-held credential",
            details={
                "support_class": "owner",
                "boundary": "credential",
                "requires_owner_authority": True,
                "requirements": [{"kind": "credentials", "summary": "an NGC API key"}],
                "question": "grant?",
            },
            pause_item=True,
        )
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={stage: (lambda row: None) for stage in REQUIRED_PIPELINE_STAGES},
            initially_paused=True,
            autonomy_store=self.store,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertTrue(report.paused)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)

    def test_mutation_control_without_the_paused_resolver_the_gate_waits(self) -> None:
        """Removing the resolver from the paused path leaves the gate pending."""
        item = _item(self.db, "Fit ok", Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "approve spend",
            details={"boundary": "spend", "question": "approve?"},
            pause_item=True,
        )
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={stage: (lambda row: None) for stage in REQUIRED_PIPELINE_STAGES},
            initially_paused=True,
            autonomy_store=self.store,
        )
        with mock.patch.object(scheduler, "_resolve_gates_pass"):
            report = scheduler.tick(max_dispatches=4)
        self.assertTrue(report.paused)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)


class AutonomyAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.path = Path(self._td.name) / "gate-autonomy.json"
        self.store = AutonomyStore(self.path)
        self.scheduler = FactoryScheduler(
            self.db,
            stage_handlers={Stage.PRE_PRODUCTION: lambda row: None},
            autonomy_store=self.store,
        )
        self.api = FactoryAPI(self.db, scheduler=self.scheduler)

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_get_report_and_post_one_switch_with_audit(self) -> None:
        response = self.api.handle("GET", "/api/gates/autonomy")
        self.assertEqual(response.status, 200)
        self.assertEqual(
            response.body["auto_approve"], {t: True for t in POLICY_GATE_TYPES}
        )
        self.assertIsNone(response.body["file_error"])
        self.assertEqual(response.body["file_overrides"], {})

        response = self.api.handle(
            "POST",
            "/api/gates/autonomy",
            {"gate_type": "ship_or_retire", "auto_approve": False, "actor": "tester"},
        )
        self.assertEqual(response.status, 200)
        self.assertFalse(response.body["auto_approve"]["ship_or_retire"])
        self.assertTrue(response.body["auto_approve"]["post_fit"])
        self.assertEqual(
            json.loads(self.path.read_text()),
            {"auto_approve": {"ship_or_retire": False}},
        )

        events = self.db.list_recent_events(
            entity_type="gate", entity_id="autonomy", limit=10
        )
        audit = [e for e in events if e.event_type == "gate.autonomy_updated"]
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0].actor, "tester")
        self.assertEqual(audit[0].payload["gate_type"], "ship_or_retire")
        self.assertFalse(audit[0].payload["auto_approve"])

    def test_post_refuses_bad_bodies_and_keeps_the_file(self) -> None:
        self.api.handle(
            "POST",
            "/api/gates/autonomy",
            {"gate_type": "post_fit", "auto_approve": False},
        )
        before = self.path.read_text()
        for body in (
            {"gate_type": "unknown_exception", "auto_approve": True},
            {"gate_type": "post_fit", "auto_approve": "no"},
            {"gate_type": "", "auto_approve": True},
            {"auto_approve": True},
        ):
            with self.subTest(body=body):
                self.assertEqual(
                    self.api.handle("POST", "/api/gates/autonomy", body).status, 400
                )
        self.assertEqual(self.path.read_text(), before)

    def test_endpoints_refuse_without_a_policy_store(self) -> None:
        bare = FactoryAPI(self.db)
        self.assertEqual(bare.handle("GET", "/api/gates/autonomy").status, 409)
        self.assertEqual(
            bare.handle(
                "POST",
                "/api/gates/autonomy",
                {"gate_type": "post_fit", "auto_approve": True},
            ).status,
            409,
        )
        no_store = FactoryAPI(
            self.db, scheduler=FactoryScheduler(self.db, stage_handlers={})
        )
        self.assertEqual(no_store.handle("GET", "/api/gates/autonomy").status, 409)

    def test_toggling_on_resolves_pending_gates_on_the_next_pass(self) -> None:
        item = _item(self.db, "Toggle", Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "approve spend",
            details={"boundary": "spend", "question": "approve?"},
            pause_item=True,
        )
        self.api.handle(
            "POST",
            "/api/gates/autonomy",
            {"gate_type": "asset_acquisition", "auto_approve": False},
        )
        self.scheduler.tick(max_dispatches=4)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        self.api.handle(
            "POST",
            "/api/gates/autonomy",
            {"gate_type": "asset_acquisition", "auto_approve": True},
        )
        self.scheduler.tick(max_dispatches=4)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)

    def test_pr_merge_switch_reads_and_flips_through_the_api(self) -> None:
        report = self.api.handle("GET", "/api/gates/autonomy").body
        self.assertTrue(report["pr_merge"])
        response = self.api.handle(
            "POST",
            "/api/gates/autonomy",
            {"gate_type": "pr_merge", "auto_approve": False, "actor": "tester"},
        )
        self.assertEqual(response.status, 200)
        self.assertFalse(response.body["pr_merge"])
        self.assertEqual(
            json.loads(self.path.read_text()), {"auto_approve": {}, "pr_merge": False}
        )
        audit = [
            event
            for event in self.db.list_recent_events(
                entity_type="gate", entity_id="autonomy", limit=20
            )
            if event.event_type == "gate.autonomy_updated"
        ]
        self.assertEqual(audit[-1].payload["gate_type"], "pr_merge")
        self.assertTrue(audit[-1].payload["pr_merge"] is False)
        response = self.api.handle(
            "POST",
            "/api/gates/autonomy",
            {"gate_type": "pr_merge", "auto_approve": True},
        )
        self.assertTrue(response.body["pr_merge"])
        self.assertEqual(
            self.api.handle(
                "POST",
                "/api/gates/autonomy",
                {"gate_type": "pr_merge", "auto_approve": "true"},
            ).status,
            400,
        )


class DecisionClassTests(unittest.TestCase):
    """The decision-class registry: derivation, defaults, switches, resolver."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.path = Path(self._td.name) / "gate-autonomy.json"
        self.store = AutonomyStore(self.path)

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _resolve(self, classes: dict[str, bool] | None = None) -> dict:
        return resolve_owner_gates(
            self.db,
            self.store.resolve(),
            classes if classes is not None else self.store.resolve_classes(),
        )

    def test_every_existing_gate_shape_derives_one_stable_class(self) -> None:
        cases = [
            ("post_fit", {"support_class": "owner"}, "post_fit"),
            ("license_unlock", {"question": "accept?"}, "licence"),
            ("ship_or_retire", {"recommendation": "ship"}, "ship_or_retire"),
            ("ship_or_retire", {"recommendation": "retire"}, "ship_or_retire"),
            ("ship_or_retire", {}, "ambiguity"),
            ("asset_acquisition", {"support_class": "owner"}, "spend"),
            ("asset_acquisition", {"boundary": "spend", "decision_kind": "spend"}, "spend"),
            (
                "asset_acquisition",
                {"boundary": "spend", "items": [{"kind": "build"}]},
                "container_build",
            ),
            (
                "asset_acquisition",
                {"boundary": "spend", "items": [{"kind": "download"}]},
                "model_download",
            ),
            (
                "asset_acquisition",
                {"boundary": "spend", "items": [{"kind": "build"}, {"kind": "download"}]},
                "container_build",
            ),
            (
                "asset_acquisition",
                {"boundary": "spend", "items": [{"kind": "upload"}]},
                "spend",
            ),
            (
                "asset_acquisition",
                {"boundary": "spend", "needs_container_build": True},
                "container_build",
            ),
            ("asset_acquisition", {"needs_download": True}, "model_download"),
            (
                "asset_acquisition",
                {"support_class": "owner", "requirements": [{"kind": "download"}]},
                "model_download",
            ),
            (
                "asset_acquisition",
                {"support_class": "owner", "requirements": [{"kind": "build"}]},
                "container_build",
            ),
            (
                "failure_triage",
                {"support_class": "owner", "requirements": [{"kind": "retry"}]},
                "failure_triage",
            ),
            (
                "failure_triage",
                {"support_class": "owner", "requirements": [{"kind": "spend"}]},
                "spend",
            ),
            ("failure_triage", {"boundary": "spend"}, "spend"),
            (
                "failure_triage",
                {"boundary": "spend", "requirements": [{"kind": "build"}]},
                "container_build",
            ),
            (
                "failure_triage",
                {"boundary": "spend", "requirements": [{"kind": "download"}]},
                "model_download",
            ),
            ("failure_triage", {"boundary": "external_access"}, "external_access"),
            ("failure_triage", {"boundary": "credentials"}, "credentials"),
            ("failure_triage", {"boundary": "licence"}, "licence"),
            (
                "failure_triage",
                {"boundary": "hardware", "on_approval": "swap the node"},
                "spend",
            ),
            ("failure_triage", {"boundary": "hardware"}, "ambiguity"),
            ("unknown_exception", {}, "ambiguity"),
        ]
        for gate_type, details, expected in cases:
            with self.subTest(gate_type=gate_type, details=details):
                self.assertEqual(
                    decision_class({"gate_type": gate_type, "details": details}),
                    expected,
                )

    def test_class_defaults_keep_routine_classes_on_and_outside_ones_off(self) -> None:
        classes = default_decision_classes()
        self.assertEqual(set(classes), set(DECISION_CLASSES))
        for name in ("post_fit", "model_download", "spend", "container_build", "ship_or_retire"):
            self.assertTrue(classes[name], name)
        for name in ("external_access", "credentials", "licence", "ambiguity"):
            self.assertFalse(classes[name], name)
        # Builds and incomplete requests have no executable decision today.
        # Builds are executable in this tree; the switch alone decides.
        self.assertTrue(DECISION_CLASSES["container_build"]["executable"])
        self.assertFalse(DECISION_CLASSES["ambiguity"]["executable"])
        self.assertEqual(
            [risk for risk, _label in RISK_LEVELS], ["low", "medium", "high"]
        )

    def test_store_persists_one_class_switch_and_reads_a_hand_edit_live(self) -> None:
        self.store.update_class("licence", True)
        document = json.loads(self.path.read_text())
        self.assertEqual(document["decision_classes"], {"licence": True})
        self.assertEqual(document["auto_approve"], {})
        self.assertTrue(self.store.resolve_classes()["licence"])

        document["decision_classes"]["licence"] = False
        self.path.write_text(json.dumps(document))
        os.utime(self.path, ns=(time.time_ns() + 1000, time.time_ns() + 1000))
        self.assertFalse(self.store.resolve_classes()["licence"])
        self.assertFalse(self.store.report()["decision_classes"]["licence"])

    def test_store_refuses_unknown_and_non_executable_classes(self) -> None:
        with self.assertRaises(AutonomyError):
            self.store.update_class("no_such_class", True)
        with self.assertRaises(AutonomyError):
            self.store.update_class("ambiguity", True)
        self.assertFalse(self.path.exists())
        self.assertFalse(self.store.resolve_classes()["ambiguity"])

    def test_malformed_class_block_keeps_the_last_good_map(self) -> None:
        self.store.update_class("credentials", True)
        self.path.write_text(json.dumps({"decision_classes": {"credentials": "yes"}}))
        os.utime(self.path, ns=(time.time_ns() + 1000, time.time_ns() + 1000))
        self.assertTrue(self.store.resolve_classes()["credentials"])
        self.assertIn("must be a boolean", str(self.store.file_error()))

    def test_class_switch_gates_its_class_live_without_recreating_the_store(self) -> None:
        licensed = _item(self.db, "License", Stage.FIT_ASSESSMENT)
        licence_gate = self.db.open_gate(
            licensed.id, GateType.LICENSE_UNLOCK, "accept terms", details={"question": "accept?"}
        )
        # The type master switch is on; the class default is off.
        report = self._resolve()
        self.assertEqual(report["resolved"], [])
        self.assertIs(self.db.get_gate(licence_gate.id).status, GateStatus.PENDING)

        self.store.update_class("licence", True)
        report = self._resolve()
        self.assertEqual([row["class"] for row in report["resolved"]], ["licence"])
        self.assertIs(self.db.get_gate(licence_gate.id).status, GateStatus.APPROVED)

    def test_type_master_switch_still_masters_the_class(self) -> None:
        item = _item(self.db, "Fit ok", Stage.FIT_ASSESSMENT)
        gate = self.db.open_gate(item.id, GateType.POST_FIT, "fit ok")
        policy = self.store.resolve()
        policy[GateType.POST_FIT.value] = False
        classes = self.store.resolve_classes()
        classes["post_fit"] = True
        report = resolve_owner_gates(self.db, policy, classes)
        self.assertEqual(report["resolved"], [])
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)

    def test_build_and_ambiguity_classes_never_resolve_even_when_switched_on(self) -> None:
        build_item = _item(self.db, "Build", Stage.PRE_PRODUCTION)
        build_gate = self.db.open_gate(
            build_item.id,
            GateType.ASSET_ACQUISITION,
            "build image",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "items": [{"kind": "build", "summary": "docker build"}],
            },
        )
        ship_item = _item(self.db, "Ship", Stage.INCLUSION_ASSESSMENT)
        ship_gate = self.db.open_gate(ship_item.id, GateType.SHIP_OR_RETIRE, "ship?")
        classes = self.store.resolve_classes()
        classes["container_build"] = True
        classes["ambiguity"] = True
        report = resolve_owner_gates(self.db, self.store.resolve(), classes)
        # Builds are executable in this tree (containerbuild.py runs them), so an
        # enabled container_build switch resolves; ambiguity never does.
        self.assertEqual({row["class"] for row in report["skipped"]}, {"ambiguity"})
        self.assertIs(self.db.get_gate(build_gate.id).status, GateStatus.APPROVED)
        self.assertIs(self.db.get_gate(ship_gate.id).status, GateStatus.PENDING)

    def test_download_class_resolves_under_its_default(self) -> None:
        item = _item(self.db, "Download", Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "download weights",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "items": [{"kind": "download", "summary": "hf download org/model"}],
            },
        )
        report = self._resolve()
        self.assertEqual([row["gate_id"] for row in report["resolved"]], [gate.id])
        self.assertEqual(report["resolved"][0]["class"], "model_download")

    def test_requirement_kinds_decide_the_switch_and_never_widen_to_spend(self) -> None:
        """Concrete kinds choose asset/failure classes; only unpriced money is spend."""
        download_item = _item(self.db, "Download", Stage.PRE_PRODUCTION)
        download_gate = self.db.open_gate(
            download_item.id,
            GateType.ASSET_ACQUISITION,
            "asset work",
            details={
                "support_class": "owner",
                "requirements": [
                    {"kind": "download", "summary": "hf download Org/Model@abc123"}
                ],
            },
        )
        build_item = _item(self.db, "Build", Stage.PRE_PRODUCTION)
        build_gate = self.db.open_gate(
            build_item.id,
            GateType.ASSET_ACQUISITION,
            "asset work",
            details={
                "support_class": "owner",
                "requirements": [
                    {"kind": "build", "summary": "build and push ghcr.io/org/image:tag"}
                ],
            },
        )
        retry_item = _item(self.db, "Retry", Stage.PRE_PRODUCTION)
        retry_gate = self.db.open_gate(
            retry_item.id,
            GateType.FAILURE_TRIAGE,
            "retry boot",
            details={
                "support_class": "owner",
                "requirements": [
                    {"kind": "retry", "summary": "retry the failed boot on node-35"}
                ],
                "on_approval": "retry the failed boot on node-35",
            },
        )
        spend_item = _item(self.db, "Spend", Stage.PRE_PRODUCTION)
        spend_gate = self.db.open_gate(
            spend_item.id,
            GateType.FAILURE_TRIAGE,
            "rent capacity",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "decision_kind": "spend",
                "requirements": [{"kind": "spend", "summary": "rent a second GB10 for 3 h"}],
                "on_approval": "rent a second GB10 for 3 h",
            },
        )
        report = self._resolve()
        resolved = {row["gate_id"]: row["class"] for row in report["resolved"]}
        # The converted download/build/retry shapes are technical gates, never
        # owner cards; only the genuine spend boundary stays owner-held.
        self.assertEqual(resolved, {})
        self.assertIs(self.db.get_gate(download_gate.id).status, GateStatus.PENDING)
        self.assertIs(self.db.get_gate(build_gate.id).status, GateStatus.PENDING)
        self.assertIs(self.db.get_gate(retry_gate.id).status, GateStatus.PENDING)
        self.assertIs(self.db.get_gate(spend_gate.id).status, GateStatus.PENDING)
        self.assertIn(
            spend_gate.id,
            {row["gate_id"] for row in report["skipped"]},
        )


class DecisionClassAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.path = Path(self._td.name) / "gate-autonomy.json"
        self.store = AutonomyStore(self.path)
        self.scheduler = FactoryScheduler(
            self.db,
            stage_handlers={Stage.PRE_PRODUCTION: lambda row: None},
            autonomy_store=self.store,
        )
        self.api = FactoryAPI(self.db, scheduler=self.scheduler)

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_report_lists_classes_and_a_class_post_flips_one(self) -> None:
        report = self.api.handle("GET", "/api/gates/autonomy").body
        self.assertEqual(report["decision_classes"], default_decision_classes())
        self.assertEqual(report["class_overrides"], {})
        response = self.api.handle(
            "POST",
            "/api/gates/autonomy",
            {"decision_class": "licence", "auto_approve": True, "actor": "tester"},
        )
        self.assertEqual(response.status, 200)
        self.assertTrue(response.body["decision_classes"]["licence"])
        self.assertEqual(
            json.loads(self.path.read_text()),
            {"auto_approve": {}, "decision_classes": {"licence": True}},
        )
        audit = [
            event
            for event in self.db.list_recent_events(
                entity_type="gate", entity_id="autonomy", limit=10
            )
            if event.event_type == "gate.autonomy_updated"
        ][-1]
        self.assertEqual(audit.payload["decision_class"], "licence")
        self.assertTrue(audit.payload["auto_approve"])

    def test_a_class_post_refuses_unknown_and_non_executable_classes(self) -> None:
        before = self.path.read_text() if self.path.exists() else ""
        for body in (
            {"decision_class": "nope", "auto_approve": True},
            {"decision_class": "ambiguity", "auto_approve": True},
            {"decision_class": "", "auto_approve": True},
            {"decision_class": "licence", "auto_approve": "true"},
        ):
            with self.subTest(body=body):
                self.assertEqual(
                    self.api.handle("POST", "/api/gates/autonomy", body).status, 400
                )
        self.assertEqual(self.path.read_text() if self.path.exists() else "", before)



class StructuralChangeDecisionTests(unittest.TestCase):
    """The structural_change class is off by default and can never self-apply weakly."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "gate-autonomy.json"

    def tearDown(self) -> None:
        self._td.cleanup()

    def _gate(self, *, review_model: str = "@plan", resolver_model: str = "@task",
              verdict: str = "agree", sha: str = "a" * 64) -> Gate:
        return Gate(
            id="gate-1",
            item_id="item-1",
            gate_type=GateType.FAILURE_TRIAGE,
            status=GateStatus.PENDING,
            summary="apply the reviewed changeset",
            details={
                "boundary": "structural_change",
                "support_class": "owner",
                "changeset_sha": sha,
                "on_approval": "apply the reviewed changeset",
                "review": {"verdict": verdict},
                "review_model": review_model,
                "resolver_model": resolver_model,
            },
        )

    def test_default_is_off(self) -> None:
        self.assertFalse(default_decision_classes()["structural_change"])
        self.assertFalse(DECISION_CLASSES["structural_change"]["default"])
        self.assertEqual(decision_class(self._gate()), "structural_change")

    def test_a_class_post_flips_it(self) -> None:
        store = AutonomyStore(self.path)
        classes = store.update_class("structural_change", True)
        self.assertTrue(classes["structural_change"])

    def test_same_model_review_from_a_separate_session_is_executable(self) -> None:
        decision, _extra, _reason = gate_decision(
            self._gate(review_model="@task", resolver_model="@task")
        )
        self.assertIs(decision, GateStatus.APPROVED)

    def test_agreeing_review_by_a_separate_model_is_executable(self) -> None:
        decision, _extra, _reason = gate_decision(self._gate())
        self.assertIs(decision, GateStatus.APPROVED)

    def test_force_owner_never_auto_applies(self) -> None:
        gate = self._gate()
        gate.details["force_owner"] = True
        decision, _extra, _reason = gate_decision(gate)
        self.assertIsNone(decision)


class CreationTimeBypassTests(unittest.TestCase):
    """An enabled class decides the gate before it is written; a disabled one does not."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.path = Path(self._td.name) / "gate-autonomy.json"
        self.store = AutonomyStore(self.path)
        self.db.gate_creation_policy = lambda: GatePolicySnapshot(
            self.store.resolve(), self.store.resolve_classes(), None
        )

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _item(self, stage: Stage, status: ItemStatus = ItemStatus.RUNNING):
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title="Bypass card",
            stage=stage,
            status=status,
            track=Track.PRODUCTION,
        )

    def _events(self, item_id: str) -> list:
        return self.db.list_recent_events(entity_type="item", entity_id=item_id)

    def test_enabled_class_writes_no_gate_and_advances_in_the_same_call(self) -> None:
        item = self._item(Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "approve spend",
            details={"boundary": "spend", "question": "approve?", "fit": "yes"},
            pause_item=True,
        )
        self.assertIsNone(gate)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        row = self.db.get_item(item.id)
        self.assertIs(row.stage, Stage.PRE_PRODUCTION)
        self.assertIs(row.status, ItemStatus.QUEUED)
        auto = [e for e in self._events(item.id) if e.event_type == "autonomy.auto_approved"]
        self.assertEqual(len(auto), 1)
        payload = auto[0].payload
        self.assertEqual(payload["class"], "spend")
        self.assertEqual(payload["gate_type"], "asset_acquisition")
        self.assertEqual(payload["decision"], "approved")
        self.assertEqual(payload["evidence"]["fit"], "yes")
        self.assertTrue(payload["at"])

    def test_owner_escalation_stays_pending_even_with_creation_policy_enabled(self) -> None:
        item = self._item(Stage.PRE_PRODUCTION)
        gate = gates.open_owner_escalation(
            self.db,
            item.id,
            GateType.ASSET_ACQUISITION,
            "approve spend",
            details={
                "boundary": "spend",
                "decision_kind": "spend",
                "question": "Approve this spend?",
            },
            agent_reason="the work needs an unbudgeted purchase",
            question="Approve this spend?",
            actor="test",
        )
        self.assertIsNotNone(gate)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        self.assertEqual(self.db.list_gates(item_id=item.id, status=GateStatus.PENDING), [gate])
        self.assertFalse(
            [e for e in self._events(item.id) if e.event_type == "autonomy.auto_approved"]
        )

    def test_disabled_class_is_the_pending_gate_path_unchanged(self) -> None:
        self.store.update_class("spend", False)
        item = self._item(Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "approve spend",
            details={"boundary": "spend", "question": "approve?"},
            pause_item=True,
        )
        self.assertIsNotNone(gate)
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)
        gate_events = [
            e.event_type
            for e in self.db.list_recent_events(
                entity_type="gate", entity_id=gate.id
            )
        ]
        self.assertEqual(gate_events, ["gate.opened"])
        self.assertFalse(
            [e for e in self._events(item.id) if e.event_type == "autonomy.auto_approved"]
        )
        # The class stays off: the resolver leaves the gate for the owner.
        self.assertEqual(
            resolve_owner_gates(
                self.db, self.store.resolve(), self.store.resolve_classes()
            )["resolved"],
            [],
        )
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        # Toggled on, the same resolver pass drains the pre-existing gate.
        self.store.update_class("spend", True)
        report = resolve_owner_gates(
            self.db, self.store.resolve(), self.store.resolve_classes()
        )
        self.assertEqual([row["gate_id"] for row in report["resolved"]], [gate.id])
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)
        self.assertIs(self.db.get_item(item.id).stage, Stage.PRE_PRODUCTION)

    def test_ship_or_retire_bypass_carries_its_recommendation(self) -> None:
        item = self._item(Stage.INCLUSION_ASSESSMENT)
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "ship it",
            details={"recommendation": "ship"},
            pause_item=True,
        )
        self.assertIsNone(gate)
        row = self.db.get_item(item.id)
        self.assertIs(row.stage, Stage.INCLUSION_ASSESSMENT)
        self.assertIs(row.status, ItemStatus.QUEUED)
        auto = [
            e
            for e in self._events(item.id)
            if e.event_type == "autonomy.auto_approved"
        ][-1]
        self.assertEqual(auto.payload["class"], "ship_or_retire")
        self.assertEqual(auto.payload["recommendation"], "ship")

    def test_insufficient_repin_evidence_refuses_with_its_code(self) -> None:
        self.store.update_class("repin", True)
        item = self.db.create_item(
            kind=ItemKind.REPIN,
            title="pin drift",
            recipe_path="recipes/3d/arm.yaml",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "ship the pin",
            details={"recommendation": "ship"},
            pause_item=True,
        )
        self.assertIsNotNone(gate)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)
        skipped = [
            e.payload["reason"]
            for e in self.db.list_recent_events(
                entity_type="gate", entity_id=gate.id
            )
            if e.event_type == "gate.auto_resolve_skipped"
        ]
        self.assertEqual(len(skipped), 1)
        self.assertTrue(skipped[0].startswith("no_trigger"), skipped[0])

    def test_second_racing_call_neither_readvances_nor_duplicates(self) -> None:
        item = self._item(Stage.PRE_PRODUCTION)
        details = {"boundary": "spend", "question": "approve?"}
        self.db.open_gate(
            item.id, GateType.ASSET_ACQUISITION, "approve spend", details=details, pause_item=True
        )
        self.db.open_gate(
            item.id, GateType.ASSET_ACQUISITION, "approve spend", details=details, pause_item=True
        )
        row = self.db.get_item(item.id)
        self.assertIs(row.stage, Stage.PRE_PRODUCTION)
        self.assertIs(row.status, ItemStatus.QUEUED)
        auto = [
            e for e in self._events(item.id) if e.event_type == "autonomy.auto_approved"
        ]
        self.assertEqual(len(auto), 1)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def test_deferred_approval_applies_when_the_last_gate_clears(self) -> None:
        item = self._item(Stage.PRE_PRODUCTION)
        licence = self.db.open_gate(
            item.id,
            GateType.LICENSE_UNLOCK,
            "accept terms",
            details={"license_status": "gated", "question": "accept?"},
            pause_item=True,
        )
        self.assertIsNotNone(licence)
        self.assertIsNone(
            self.db.open_gate(
                item.id,
                GateType.ASSET_ACQUISITION,
                "approve spend",
                details={"boundary": "spend", "question": "approve?"},
                pause_item=True,
            )
        )
        held = self.db.get_item(item.id)
        self.assertIs(held.status, ItemStatus.AWAITING_APPROVAL)
        self.assertIs(held.stage, Stage.PRE_PRODUCTION)
        self.db.resolve_gate(
            licence.id,
            GateStatus.APPROVED,
            actor="operator",
            note="ok",
            next_item_stage=None,
            next_item_status=ItemStatus.QUEUED,
        )
        moved = self.db.get_item(item.id)
        self.assertIs(moved.stage, Stage.PRE_PRODUCTION)
        self.assertIs(moved.status, ItemStatus.QUEUED)
        self.assertEqual(self.db.list_gates(item_id=item.id, status=GateStatus.PENDING), [])

    def test_autonomy_overview_counts_todays_bypasses(self) -> None:
        item = self._item(Stage.PRE_PRODUCTION)
        self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "approve spend",
            details={"boundary": "spend", "question": "approve?"},
            pause_item=True,
        )
        view = overview(self.store, self.db)
        self.assertEqual(view["bypasses_today"], 1)
        rows = {row["name"]: row for row in view["rows"] if row["kind"] == "class"}
        self.assertEqual(rows["spend"]["bypassed_today"], 1)


class SupersedeClassTests(unittest.TestCase):
    """The supersede class is off by default and owns a gate that removes a recipe."""

    def test_default_is_off_and_turnable_on(self) -> None:
        self.assertFalse(default_decision_classes()["supersede"])
        self.assertFalse(DECISION_CLASSES["supersede"]["default"])
        self.assertTrue(DECISION_CLASSES["supersede"]["executable"])
        with tempfile.TemporaryDirectory() as td:
            store = AutonomyStore(Path(td) / "gate-autonomy.json")
            self.assertTrue(store.update_class("supersede", True)["supersede"])

    def test_a_supersede_gate_resolves_to_its_own_class(self) -> None:
        details = {
            "existing_recipe": "recipes/ds4/deepseek-v4.1-flash-1017.yaml",
            "served_model_name": "deepseek-ai/DeepSeek-V4.1-Flash-1017",
            "change": "vllm/nvfp4 -> sglang/fp8",
        }
        self.assertEqual(
            decision_class({"gate_type": "ship_or_retire", "details": details}), "supersede"
        )
        self.assertEqual(
            decision_class(
                {"gate_type": "ship_or_retire", "details": {"boundary": "supersede"}}
            ),
            "supersede",
        )
        # A plain ship card that merely names an existing recipe is not a supersede.
        self.assertEqual(
            decision_class(
                {
                    "gate_type": "ship_or_retire",
                    "details": {
                        "existing_recipe": "recipes/ds4/old.yaml",
                        "recommendation": "ship",
                    },
                }
            ),
            "ship_or_retire",
        )


if __name__ == "__main__":
    unittest.main()

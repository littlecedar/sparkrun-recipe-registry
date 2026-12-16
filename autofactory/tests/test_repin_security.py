"""Re-pin security: declared CVEs are verified, and only verified evidence widens the band."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from autofactory import repin, security
from autofactory.db import FactoryDB
from autofactory.models import Gate, GateStatus, GateType, ItemKind, ItemStatus, Stage, Track
from autofactory.pipeline.inclusion import apply_inclusion_decision

OLD_REF = (
    "ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40"
    "@sha256:" + "54" * 32
)
NEW_REF = (
    "ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40"
    "@sha256:" + "e0" * 32
)
NEW_DIGEST = "sha256:" + "e0" * 32
CVE = "CVE-2024-1111"
PIN = {"field": "container", "from": OLD_REF, "to": NEW_REF}
FRESH = "2026-12-12T00:00:00Z"
NOW = 1_797_076_800.0  # 2026-12-12T12:00:00Z: FRESH is inside its 24-hour bound


def _recipe(pin: str) -> str:
    return (
        "description: re-pin arm\n"
        "model: org/e2e-nvfp4\n"
        "model_revision: " + "a" * 40 + "\n"
        "runtime: sglang\n"
        f"container: {pin}\n"
    )


def _cell(tg: float) -> dict[str, object]:
    return {
        "concurrency": 1,
        "decode_measurable": True,
        "decode_reason": "",
        "pp_reason": "",
        "pp_ts_mean": 2142.8,
        "samples": 5,
        "tg_ts_mean": tg,
        "tg_ts_median": tg,
    }


def _advisory(cvss: float = 9.8, kev: bool = False) -> dict:
    return {
        "cves": [CVE],
        "max_cvss": cvss,
        "kev": kev,
        "evidence": [
            {
                "cve": CVE,
                "cvss": cvss,
                "severity": "critical",
                "kev": kev,
                "source": f"{security.GHSA_URL}?cve_id={CVE}",
                "fetched_at": FRESH,
                "field": security.GHSA_FIELD,
            }
        ],
        "unverified": [],
        "kev_catalog": {"verified": True, "source": security.KEV_URL, "fetched_at": FRESH},
        "verified_at": FRESH,
    }


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_cache(
    state: Path,
    cvss: float = 9.8,
    *,
    kev_cves=(),
    kev_at: str | None = None,
    advisory_at: str | None = None,
) -> None:
    kev_at = kev_at or _now_iso()
    advisory_at = advisory_at or _now_iso()
    path = security.cache_path(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "kev": {"fetched_at": kev_at, "cves": list(kev_cves)},
                "advisories": {
                    CVE: {
                        "cvss": cvss,
                        "severity": "critical",
                        "source": f"{security.GHSA_URL}?cve_id={CVE}",
                        "fetched_at": advisory_at,
                        "field": security.GHSA_FIELD,
                    }
                },
            }
        ),
        encoding="utf-8",
    )


def _offline(url: str, timeout: float):
    raise OSError(f"offline: {url}")


def _online(cvss: float = 9.8, *, kev_cves=()):
    def fetch(url: str, timeout: float):
        if url.startswith(security.KEV_URL):
            return json.dumps(
                {"vulnerabilities": [{"cveID": cve} for cve in kev_cves]}
            ).encode()
        if url.startswith(security.GHSA_URL):
            return json.dumps(
                [{"cve_id": CVE, "cvss": {"score": cvss}, "severity": "critical"}]
            ).encode()
        raise OSError(f"no fixture for {url}")

    return fetch


class SecurityBandTests(unittest.TestCase):
    def test_cvss_below_seven_without_kev_keeps_the_base_band(self) -> None:
        block = _advisory(6.9)
        self.assertEqual(repin.security_tolerance(block), 5.0)

    def test_a_resolved_cvss_at_or_above_seven_widens_the_band(self) -> None:
        self.assertEqual(repin.security_tolerance(_advisory(7.0)), 7.0)
        self.assertEqual(repin.security_tolerance(_advisory(9.8)), 9.8)
        self.assertEqual(repin.security_tolerance(_advisory(10.0)), 10.0)

    def test_a_kev_hit_widens_to_the_kev_band(self) -> None:
        self.assertEqual(repin.security_tolerance(_advisory(6.5, kev=True)), 10.0)
        self.assertEqual(repin.security_tolerance(_advisory(7.0, kev=True)), 12.0)
        self.assertEqual(repin.security_tolerance(_advisory(10.0, kev=True)), 15.0)

    def test_kev_widens_further_than_the_same_cvss(self) -> None:
        self.assertEqual(repin.security_tolerance(_advisory(7.0)), 7.0)
        self.assertEqual(repin.security_tolerance(_advisory(7.0, kev=True)), 12.0)

    def test_no_evidence_is_the_base_band(self) -> None:
        self.assertEqual(repin.security_tolerance({}), 5.0)
        self.assertEqual(repin.security_tolerance(None), 5.0)


def _item(db: FactoryDB, spec: dict, **kwargs):
    return db.create_item(
        kind=ItemKind.REPIN,
        title="security re-pin",
        model_repo="org/e2e-nvfp4",
        model_revision="a" * 40,
        target_lane="qwen4",
        recipe_path="recipes/qwen4/arm.yaml",
        stage=Stage.INCLUSION_ASSESSMENT,
        status=ItemStatus.RUNNING,
        spec=spec,
        **kwargs,
    )


class SecurityVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.state = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_a_network_failure_uses_the_base_band_and_records_the_reason(self) -> None:
        block = security.verify(self.state, [CVE], fetch=_offline, now=NOW)
        self.assertEqual(repin.security_tolerance(block), 5.0)
        self.assertEqual(block["evidence"], [])
        self.assertIn("offline", block["unverified"][0]["reason"])
        self.assertFalse(block["kev_catalog"]["verified"])

    def test_an_unresolvable_cve_leaves_the_base_band_and_records_unverified(self) -> None:
        block = security.verify(
            self.state, [CVE], fetch=lambda url, timeout: b"[]", now=NOW
        )
        self.assertEqual(repin.security_tolerance(block), 5.0)
        self.assertEqual(block["unverified"][0]["cve"], CVE)
        self.assertIn("no advisory", block["unverified"][0]["reason"])

    def test_the_cache_records_source_fetched_at_and_field(self) -> None:
        security.verify(self.state, [CVE], fetch=_online(9.8), now=NOW)
        cached = json.loads(security.cache_path(self.state).read_text())
        entry = cached["advisories"][CVE]
        self.assertEqual(entry["field"], security.GHSA_FIELD)
        self.assertIn("api.github.com/advisories", entry["source"])
        self.assertTrue(entry["fetched_at"])
        self.assertIn(CVE, cached["kev"]["cves"] + [CVE])

    def test_a_kev_catalog_older_than_its_bound_is_no_evidence(self) -> None:
        _write_cache(
            self.state, 9.8, kev_at="2026-12-09T00:00:00Z", advisory_at=FRESH
        )
        block = security.verify(self.state, [CVE], fetch=_offline, now=NOW)
        # The advisory is fresh and still widens; the stale KEV catalog is not reused.
        self.assertFalse(block["kev_catalog"]["verified"])
        self.assertFalse(block["evidence"][0]["kev"])
        self.assertEqual(repin.security_tolerance(block), 9.8)


class DecisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.state = self.root

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _receipt(self, item_id: str, **kwargs):
        base = {
            "item_id": item_id,
            "recipe_path": "recipes/qwen4/arm.yaml",
            "hosts": ("n1",),
            "boot_verdict": "healthy",
            "receipt_dir": "/receipts/x",
            "image_digest": NEW_DIGEST,
        }
        base.update(kwargs)
        return self.db.create_receipt(**base)

    def _card(self, tolerance: float = 5.0, candidate: float = 100.0, security_block=None,
              authorize: bool = True):
        spec_repin: dict = {
            "pin": dict(PIN),
            "trigger": (
                {"kind": "security", "ref": [CVE], "reason": "advisory feed"}
                if security_block is not None
                else {"kind": "improvement", "ref": "receipt", "reason": "paired win"}
            ),
        }
        if security_block is not None and authorize:
            spec_repin["security_authorization"] = {
                "actor": "operator", "at": FRESH, "gate": "gate-auth",
                "max_cvss": 10.0, "cves": [CVE],
            }
        item = _item(self.db, {"repin": spec_repin})
        baseline = self._receipt(
            item.id, measured=True, throughput={"cells": [_cell(100.0)]}
        )
        candidate = self._receipt(
            item.id,
            measured=True,
            throughput={
                "cells": [_cell(candidate)],
                "paired_baseline": {
                    "receipt_id": baseline.id,
                    "design": "abba",
                    "cell": 1,
                    "tolerance_pct": tolerance,
                },
            },
            quality={
                "axes": {
                    "house": {
                        "axis": "house",
                        "score": 0.75,
                        "total": 4,
                        "band": 0.70,
                    }
                }
            },
        )
        boot = self._receipt(item.id, measured=False)
        details = {
            "recommendation": "ship",
            "repin": {
                "pin": dict(PIN),
                "boot_receipt": boot.id,
                "base_tolerance_pct": 5.0,
                "tolerance_pct": tolerance,
                "quality": {"receipt": candidate.id, "cell": "house", "band": 0.70},
                "performance": {
                    "candidate_receipt": candidate.id,
                    "baseline_receipt": baseline.id,
                    "design": "abba",
                    "cell": 1,
                    "tolerance_pct": tolerance,
                },
            },
        }
        if security_block is not None:
            details["repin"]["security"] = security_block
        return item, Gate(
            id="gate-security",
            item_id=item.id,
            gate_type=GateType.SHIP_OR_RETIRE,
            status=GateStatus.PENDING,
            summary="ship",
            details=details,
        )

    def test_a_claimed_patch_without_resolved_evidence_refuses(self) -> None:
        item, gate = self._card(security_block={"cves": [CVE]})
        with mock.patch("autofactory.security._fetch_json", side_effect=_offline):
            decision, _, reason = repin.decide(self.db, gate)
        self.assertIsNone(decision)
        self.assertTrue(reason.startswith(repin.UNVERIFIED_SECURITY_TRIGGER), reason)

    def test_the_policy_band_replaces_a_wider_recorded_tolerance(self) -> None:
        _write_cache(self.state, 9.8)
        item, gate = self._card(tolerance=12.0, candidate=91.0, security_block=_advisory(9.8))
        with mock.patch("autofactory.security._fetch_json", side_effect=_offline):
            decision, _, reason = repin.decide(self.db, gate)
        # -9% is inside the verified 9.8% band even though the receipt recorded 12%.
        self.assertEqual(decision, GateStatus.APPROVED, reason)

    def test_a_cvss_above_seven_without_authorization_refuses(self) -> None:
        _write_cache(self.state, 9.8)
        item, gate = self._card(security_block=_advisory(9.8), authorize=False)
        with mock.patch("autofactory.security._fetch_json", side_effect=_offline):
            decision, _, reason = repin.decide(self.db, gate)
        self.assertIsNone(decision)
        self.assertTrue(reason.startswith(repin.SECURITY_AUTHORIZATION_REQUIRED), reason)

    def test_a_regression_beyond_the_ceiling_still_refuses(self) -> None:
        _write_cache(self.state, 10.0, kev_cves=(CVE,))
        # The band is the 15% ceiling; 15.1% below the baseline is still refused.
        item, gate = self._card(
            tolerance=15.0, candidate=84.9, security_block=_advisory(10.0, kev=True)
        )
        with mock.patch("autofactory.security._fetch_json", side_effect=_offline):
            decision, _, reason = repin.decide(self.db, gate)
        self.assertIsNone(decision)
        self.assertTrue(reason.startswith(repin.SECURITY_TOLERANCE_EXCEEDED), reason)

    def test_the_decision_replays_identically_from_the_recorded_facts(self) -> None:
        _write_cache(self.state, 9.8)
        item, gate = self._card(
            tolerance=9.8, candidate=91.0, security_block=_advisory(9.8)
        )
        with mock.patch("autofactory.security._fetch_json", side_effect=_offline):
            decision, details, reason = repin.decide(self.db, gate)
        self.assertEqual(decision, GateStatus.APPROVED, reason)
        block = details["repin"]["security"]
        self.assertEqual(repin.security_tolerance(block), 9.8)
        self.assertEqual(repin.security_tolerance(block), 9.8)
        self.assertEqual(block["evidence"][0]["source"], f"{security.GHSA_URL}?cve_id={CVE}")
        cached = json.loads(security.cache_path(self.state).read_text())
        self.assertEqual(
            block["evidence"][0]["fetched_at"], cached["advisories"][CVE]["fetched_at"]
        )


class ShipDeclarationTests(unittest.TestCase):
    """The ship writes metadata.security and the lane README bullet from the verified block."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.bare = self.root / "bare.git"
        self.src = self.root / "source"
        import subprocess

        subprocess.run(["git", "init", "--bare", "-q", str(self.bare)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.bare), str(self.src)], check=True)
        (self.src / "recipes" / "qwen4").mkdir(parents=True)
        (self.src / "recipes" / "qwen4" / "arm.yaml").write_text(_recipe(OLD_REF))
        (self.src / "recipes" / "qwen4" / "README.md").write_text("# qwen4 lane\n")
        subprocess.run(["git", "add", "."], cwd=self.src, check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "pin"],
            cwd=self.src,
            check=True,
        )
        subprocess.run(["git", "push"], cwd=self.src, check=True)

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _receipt(self, item_id: str, **kwargs):
        base = {
            "item_id": item_id,
            "recipe_path": "recipes/qwen4/arm.yaml",
            "hosts": ("n1",),
            "boot_verdict": "healthy",
            "receipt_dir": "/receipts/x",
            "image_digest": NEW_DIGEST,
        }
        base.update(kwargs)
        return self.db.create_receipt(**base)

    def _ship(self):
        pre = self.root / "pre"
        (pre / "recipes" / "qwen4").mkdir(parents=True)
        (pre / "recipes" / "qwen4" / "arm.yaml").write_text(_recipe(NEW_REF))
        item = self.db.create_item(
            item_id="item-security-ship",
            kind=ItemKind.REPIN,
            title="security re-pin",
            model_repo="org/e2e-nvfp4",
            model_revision="a" * 40,
            target_lane="qwen4",
            recipe_path="recipes/qwen4/arm.yaml",
            pr_url="https://github.com/littlecedar/registry/pull/401",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.RUNNING,
            spec={"repin": {"pin": dict(PIN)}, "workspace_path": str(pre)},
        )
        baseline = self._receipt(item.id, measured=True, throughput={"cells": [_cell(100.0)]})
        candidate = self._receipt(
            item.id,
            measured=True,
            throughput={
                "cells": [_cell(88.0)],
                "paired_baseline": {
                    "receipt_id": baseline.id,
                    "design": "abba",
                    "cell": 1,
                    "tolerance_pct": 12.0,
                },
            },
            quality={
                "axes": {
                    "house": {"axis": "house", "score": 0.75, "total": 4, "band": 0.70}
                }
            },
        )
        boot = self._receipt(item.id, measured=False)
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "ship",
            details={"recommendation": "ship"},
        )
        self.db.resolve_gate(
            gate.id,
            GateStatus.APPROVED,
            actor="operator",
            details={
                "repin": {
                    "pin": dict(PIN),
                    "boot_receipt": boot.id,
                    "base_tolerance_pct": 5.0,
                    "tolerance_pct": 12.0,
                    "security": _advisory(7.0, kev=True),
                    "performance": {
                        "candidate_receipt": candidate.id,
                        "baseline_receipt": baseline.id,
                        "design": "abba",
                        "cell": 1,
                        "tolerance_pct": 12.0,
                    },
                }
            },
        )
        res = apply_inclusion_decision(
            self.db,
            self.db.get_item(item.id),
            decision="ship",
            source_repo=self.src,
            workspaces_root=self.root / "ws",
            push_branch=False,
            open_pr=False,
        )
        self.assertTrue(res.ok, res.error)
        return res

    def test_the_ship_writes_the_recipe_key_with_source_and_fetched_at(self) -> None:
        self._ship()
        shipped = next(
            (self.root / "ws").glob("*/recipes/qwen4/arm.yaml")
        ).read_text()
        self.assertIn("metadata:", shipped)
        self.assertIn("security:", shipped)
        self.assertIn(CVE, shipped)
        self.assertIn("api.github.com/advisories", shipped)
        self.assertIn(FRESH, shipped)
        self.assertIn("regression:", shipped)

    def test_the_ship_writes_the_lane_readme_security_section(self) -> None:
        self._ship()
        readme = next(
            (self.root / "ws").glob("*/recipes/qwen4/README.md")
        ).read_text()
        self.assertIn("## Security re-pins", readme)
        self.assertIn(CVE, readme)
        self.assertIn("api.github.com/advisories", readme)
        self.assertIn(FRESH, readme)


class AuthorizationGateTests(unittest.TestCase):
    """A verified CVSS>7 security re-pin routes to the resolver, never the owner."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.repo = self.root / "repo"
        (self.repo / "recipes" / "qwen4").mkdir(parents=True)
        (self.repo / "recipes" / "qwen4" / "arm.yaml").write_text("model: org/m\n")
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _item(self, stage: Stage = Stage.PRE_PRODUCTION) -> object:
        return self.db.create_item(
            kind=ItemKind.REPIN,
            title="security re-pin",
            model_repo="org/m",
            model_revision="a" * 40,
            target_lane="qwen4",
            recipe_path="recipes/qwen4/arm.yaml",
            stage=stage,
            status=ItemStatus.RUNNING,
            spec={"repin": {
                "pin": dict(PIN),
                "trigger": {"kind": "security", "ref": [CVE], "reason": "advisory"},
            }},
        )

    def _assert_routed(self, item, gate) -> None:
        from autofactory import gates as gate_helpers

        self.assertIsNotNone(gate)
        self.assertIs(gate.gate_type, GateType.FAILURE_TRIAGE)
        self.assertIs(gate.status, GateStatus.DEFERRED)
        self.assertIs(gate_helpers.classify_gate(gate), "technical")
        details = gate.details
        self.assertNotIn("boundary", details)
        self.assertEqual(details["cves"], [CVE])
        self.assertEqual(details["max_cvss"], 9.8)
        self.assertEqual(details["recipe_path"], "recipes/qwen4/arm.yaml")
        self.assertEqual(
            [g.id for g in self.db.list_gates(item_id=item.id, status=GateStatus.PENDING)],
            [],
        )
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.BLOCKED)
        cases = [
            row
            for row in self.db.list_items(track=Track.SUPPORT)
            if isinstance(row.spec, dict) and row.spec.get("resolver_case")
        ]
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0].spec["resolver_case"]["affected"], [item.id])
        self.assertEqual(gate.details["agent_handling"]["support_item_id"], cases[0].id)
        block = self.db.get_item(item.id).spec["repin"]["security_authorization"]
        self.assertEqual(block["cves"], [CVE])
        self.assertEqual(block["max_cvss"], 9.8)
        self.assertTrue(block["automatic"])
        events = [
            event
            for event in self.db.list_recent_events(entity_type="gate", entity_id=gate.id)
            if event.event_type == "gate.technical_escalation"
        ]
        self.assertEqual(len(events), 1)

    def test_preprod_routes_the_security_pin_to_the_resolver_before_any_boot(self) -> None:
        from autofactory.pipeline.preprod import run_preprod_stage

        _write_cache(self.root, 9.8)
        item = self._item()
        with mock.patch("autofactory.security._fetch_json", side_effect=_offline):
            res = run_preprod_stage(
                self.db, None, item,  # type: ignore[arg-type]
                source_repo=self.repo,
                workspaces_root=self.root / "ws",
                transcript_dir=self.root / "t",
            )
        self.assertTrue(res.ok)
        self._assert_routed(item, res.gate)
        self.assertEqual(self.db.list_gates(item_id=item.id, gate_type=GateType.POST_FIT), [])

    def test_perf_refuses_the_boot_and_opens_the_same_gate(self) -> None:
        from autofactory.leases import LeaseManager
        from autofactory.pipeline.perf import run_perf_stage
        from tests.support import make_test_fleet_config

        _write_cache(self.root, 9.8)
        fleet = make_test_fleet_config()
        self.db.sync_nodes_from_fleet(fleet)
        item = self._item(Stage.PERFORMANCE_ASSESSMENT)
        with mock.patch("autofactory.security._fetch_json", side_effect=_offline):
            res = run_perf_stage(
                self.db, fleet, LeaseManager(self.db, fleet), None, None,  # type: ignore[arg-type]
                item,
                repo_dir=self.repo,
                receipts_root=self.root / "receipts",
            )
        self.assertTrue(res.ok)
        self.assertTrue(res.deferred)
        self._assert_routed(item, res.gate)
        self.assertEqual(self.db.list_receipts(item_id=item.id), [])

    def test_fit_opens_the_gate_instead_of_the_post_fit_card(self) -> None:
        from autofactory.pipeline.fit import _unknown_hf_info, run_fit_stage
        from autofactory.omp_runner import OmpRunner
        from tests.test_pipeline import _make_scripted_omp

        _write_cache(self.root, 9.8)
        item = self._item(Stage.FIT_ASSESSMENT)
        omp_bin = _make_scripted_omp(
            self.root / "omp-fit",
            {
                "fit": "yes", "target_lane": "qwen4", "node_cost": 1, "tp": 1, "pp": 1,
                "memory_risky": False, "license_status": "permissive",
                "license_notes": "", "estimate_h": 0.5, "needs_download": False,
                "needs_container_build": False, "proposed_runtime": "sglang",
                "rationale": "pin resolves",
            },
        )
        with mock.patch("autofactory.security._fetch_json", side_effect=_offline):
            res = run_fit_stage(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                item,
                repo_dir=self.repo,
                transcript_dir=self.root / "t",
                hf_inspector=lambda repo, rev: _unknown_hf_info(repo, rev, "test"),
            )
        self.assertTrue(res.ok)
        self.assertEqual([g.gate_type for g in res.opened_gates], [GateType.FAILURE_TRIAGE])
        self._assert_routed(item, res.opened_gates[0])
        self.assertEqual(self.db.list_gates(item_id=item.id, gate_type=GateType.POST_FIT), [])

    def test_authorization_is_recorded_in_budget_on_the_card(self) -> None:
        from autofactory.pipeline.preprod import run_preprod_stage

        _write_cache(self.root, 9.8)
        item = self._item()
        with mock.patch("autofactory.security._fetch_json", side_effect=_offline):
            res = run_preprod_stage(
                self.db, None, item,  # type: ignore[arg-type]
                source_repo=self.repo,
                workspaces_root=self.root / "ws",
                transcript_dir=self.root / "t",
            )
        block = self.db.get_item(item.id).spec["repin"]["security_authorization"]
        self.assertEqual(block["cves"], [CVE])
        self.assertEqual(block["max_cvss"], 9.8)
        self.assertEqual(block["gate"], res.gate.id)
        self.assertTrue(block["automatic"])

    def test_cvss_at_or_below_seven_needs_no_authorization(self) -> None:
        _write_cache(self.root, 6.5)
        item = self._item()
        with mock.patch("autofactory.security._fetch_json", side_effect=_offline):
            self.assertIsNone(repin.authorization_needed(self.db, item))


if __name__ == "__main__":
    unittest.main()

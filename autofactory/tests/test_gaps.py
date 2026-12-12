"""Unit tests for the pure gap logic: windows, the lift rule, and validation."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from autofactory.gaps import (
    GAP_MIN_WINDOW_S,
    GapValidationError,
    gap_has_future_window,
    fence_removal_needs_confirmation,
    gap_lifts,
    next_window,
    sparkrun_checks,
    sparkrun_status_match,
    validate_gap,
    validate_workload,
    window_at,
    window_missed,
)
from autofactory.models import Gap, GapState, Lease, LeasePurpose

WORKLOAD = {
    "kind": "container",
    "name": "spark-serve",
    "stop": "docker stop spark-serve",
    "gone_check": "docker ps -q -f name=spark-serve",
    "start": "docker start spark-serve",
    "healthy_check": "curl -fsS http://127.0.0.1:8000/healthz",
}


def _ts(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()


def _gap(**overrides: object) -> Gap:
    fields: dict[str, object] = {
        "id": "gap-1",
        "fence_lease_id": "fence-1",
        "start_at": _ts("2026-01-05T09:00:00"),
        "end_at": _ts("2026-01-05T10:00:00"),
        "reason": "nightly window",
        "creator": "operator",
        "state": GapState.IDLE,
    }
    fields.update(overrides)
    return Gap(**fields)  # type: ignore[arg-type]


def _daily(**overrides: object) -> Gap:
    base: dict[str, object] = {
        "weekdays": (0, 1, 2, 3, 4, 5, 6),
        "recur_start": "09:00",
        "recur_end": "10:00",
        "timezone": "UTC",
    }
    base.update(overrides)
    return _gap(**base)


def _fence(**overrides: object) -> Lease:
    fields: dict[str, object] = {
        "id": "fence-1",
        "item_id": None,
        "holder": "operator",
        "purpose": LeasePurpose.FENCE,
        "node_ids": ("node-30",),
        "permanent": True,
        "workload": "production-serve",
        "workload_spec": dict(WORKLOAD),
        "reason": "keeps the serve",
    }
    fields.update(overrides)
    return Lease(**fields)  # type: ignore[arg-type]


def _request(**overrides: object) -> dict[str, object]:
    fields: dict[str, object] = {
        "start_at": _ts("2026-01-05T09:00:00"),
        "end_at": _ts("2026-01-05T10:00:00"),
        "reason": "nightly window",
        "creator": "operator",
    }
    fields.update(overrides)
    return fields


class WindowBoundaryTests(unittest.TestCase):
    def test_one_time_window_includes_start_and_excludes_end(self) -> None:
        gap = _gap(start_at=1000.0, end_at=2000.0)
        self.assertIsNone(window_at(gap, 999.999))
        self.assertEqual(window_at(gap, 1000.0), (1000.0, 2000.0))
        self.assertEqual(window_at(gap, 1999.999), (1000.0, 2000.0))
        self.assertIsNone(window_at(gap, 2000.0))

    def test_gap_lifts_only_when_open_inside_the_window(self) -> None:
        for state, expected in (
            (GapState.IDLE, False),
            (GapState.OPENING, False),
            (GapState.OPEN, True),
            (GapState.CLOSING, False),
            (GapState.FAILED, False),
        ):
            gap = _gap(start_at=1000.0, end_at=2000.0, state=state)
            self.assertIs(gap_lifts(gap, 1500.0), expected, state.value)
            self.assertIs(gap_lifts(gap, 2000.0), False, state.value)

    def test_cancelled_gap_never_lifts_even_when_open(self) -> None:
        gap = _gap(
            start_at=1000.0,
            end_at=2000.0,
            state=GapState.OPEN,
            cancelled_at="2026-01-05T00:00:00Z",
        )
        self.assertFalse(gap_lifts(gap, 1500.0))
        self.assertIsNone(window_at(gap, 1500.0))


class RecurrenceTests(unittest.TestCase):
    def test_daily_recurrence_finds_each_day_window(self) -> None:
        gap = _daily()
        tuesday = _ts("2026-01-06T09:30:00")
        expected = (_ts("2026-01-06T09:00:00"), _ts("2026-01-06T10:00:00"))
        self.assertEqual(window_at(gap, tuesday), expected)
        self.assertIsNone(window_at(gap, _ts("2026-01-06T08:59:59")))

    def test_weekday_recurrence_skips_the_weekend(self) -> None:
        gap = _daily(weekdays=(0,))
        self.assertIsNone(window_at(gap, _ts("2026-01-06T09:30:00")))  # Tuesday
        self.assertEqual(next_window(gap, _ts("2026-01-06T09:30:00")),
                         (_ts("2026-01-12T09:00:00"), _ts("2026-01-12T10:00:00")))

    def test_cross_midnight_window_belongs_to_its_start_day(self) -> None:
        gap = _gap(
            start_at=_ts("2026-01-05T23:00:00"),
            end_at=_ts("2026-01-06T02:00:00"),
            weekdays=(0,),
            recur_start="23:00",
            recur_end="02:00",
            timezone="UTC",
        )
        expected = (_ts("2026-01-05T23:00:00"), _ts("2026-01-06T02:00:00"))
        self.assertEqual(window_at(gap, _ts("2026-01-05T23:30:00")), expected)
        self.assertEqual(window_at(gap, _ts("2026-01-06T01:30:00")), expected)
        self.assertIsNone(window_at(gap, _ts("2026-01-06T23:30:00")))  # Tuesday

    def test_dst_transition_changes_real_duration_not_the_wall_clock_window(self) -> None:
        # Europe/Berlin springs forward 2026-03-29 02:00 -> 03:00 and falls back
        # 2026-10-25 03:00 -> 02:00.  A 01:30-03:30 local window is one hour
        # short on the spring day and three hours long on the autumn day.
        def berlin(anchor: str) -> Gap:
            start_at = datetime.fromisoformat(anchor).replace(
                tzinfo=timezone.utc
            ).timestamp()
            return Gap(
                id="gap-dst",
                fence_lease_id="fence-1",
                start_at=start_at,
                end_at=start_at + 2 * 3600,
                reason="dst window",
                creator="operator",
                weekdays=tuple(range(7)),
                recur_start="01:30",
                recur_end="03:30",
                timezone="Europe/Berlin",
            )

        # Anchor 2026-03-27 00:30Z is 01:30 CET; the recurrence is wall-clock.
        spring = berlin("2026-03-27T00:30:00")
        spring_window = window_at(spring, _ts("2026-03-29T00:30:00"))  # 02:30 CEST
        assert spring_window is not None
        self.assertEqual(spring_window[1] - spring_window[0], 3600.0)

        fall = Gap(
            id="gap-dst2",
            fence_lease_id="fence-1",
            start_at=datetime.fromisoformat("2026-10-23T23:30:00")
            .replace(tzinfo=timezone.utc)
            .timestamp(),
            end_at=datetime.fromisoformat("2026-10-24T01:30:00")
            .replace(tzinfo=timezone.utc)
            .timestamp(),
            reason="dst window",
            creator="operator",
            weekdays=tuple(range(7)),
            recur_start="01:30",
            recur_end="03:30",
            timezone="Europe/Berlin",
        )
        fall_window = window_at(fall, _ts("2026-10-24T23:30:00"))  # 01:30 CEST on the 25th
        assert fall_window is not None
        self.assertEqual(fall_window[1] - fall_window[0], 3 * 3600.0)


class MissedAndFutureWindowTests(unittest.TestCase):
    def test_future_window_requires_a_window_at_or_after_now(self) -> None:
        past = _gap(start_at=1000.0, end_at=2000.0)
        self.assertFalse(gap_has_future_window(past, 3000.0))
        upcoming = _gap(start_at=4000.0, end_at=5000.0)
        self.assertTrue(gap_has_future_window(upcoming, 3000.0))
        current = _gap(start_at=1000.0, end_at=5000.0)
        self.assertTrue(gap_has_future_window(current, 3000.0))
        finished = _daily(recur_until=_ts("2026-01-05T10:00:00"))
        self.assertFalse(gap_has_future_window(finished, _ts("2026-02-01T00:00:00")))

    def test_missed_window_is_recorded_once_and_never_for_an_open_gap(self) -> None:
        gap = _gap(start_at=1000.0, end_at=2000.0)
        self.assertEqual(window_missed(gap, 3000.0), (1000.0, 2000.0))
        recorded = _gap(start_at=1000.0, end_at=2000.0, window_end_at=2000.0)
        self.assertIsNone(window_missed(recorded, 3000.0))
        open_gap = _gap(start_at=1000.0, end_at=2000.0, state=GapState.OPEN)
        self.assertIsNone(window_missed(open_gap, 3000.0))
        inside = _gap(start_at=1000.0, end_at=5000.0)
        self.assertIsNone(window_missed(inside, 3000.0))


class WorkloadValidationTests(unittest.TestCase):
    RECIPE = "@littlecedar/deepseek-v4.1-flash-knapcio-tp4-1m-sglang"
    SPARKRUN = {
        "kind": "sparkrun",
        "name": RECIPE,
        "stop": f"sparkrun stop {RECIPE} -H host-a",
        "start": f"sparkrun run {RECIPE} -H host-a",
    }

    def test_a_complete_record_is_normalized(self) -> None:
        self.assertEqual(validate_workload(WORKLOAD), WORKLOAD)

    def test_a_sparkrun_record_derives_narrow_positive_checks(self) -> None:
        normalized = validate_workload(dict(self.SPARKRUN))
        checks = sparkrun_checks(self.RECIPE)
        self.assertEqual(normalized["gone_check"], checks["gone_check"])
        self.assertEqual(normalized["healthy_check"], checks["healthy_check"])
        # The gone test is the positive form of the health test, never health
        # with a trailing `&& false` (a check that can never pass).
        self.assertNotIn("&& false", normalized["gone_check"])
        # sparkrun status prints the recipe path, so the match is the trailing
        # <name>.yaml component, not the @registry/name ref.
        self.assertIn(
            "/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml",
            normalized["healthy_check"],
        )
        self.assertNotIn("@littlecedar", normalized["healthy_check"])
        self.assertEqual(
            sparkrun_status_match(self.RECIPE),
            "/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml",
        )
        self.assertEqual(
            sparkrun_status_match(
                "/home/red/.local/share/autofactory-stage/run-x/recipes/"
                "littlecedar/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml"
            ),
            "/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml",
        )

    def test_sparkrun_checks_run_against_sparkrun_status(self) -> None:
        checks = sparkrun_checks(self.RECIPE)

        def run(command: str, status_output: str, status_rc: int = 0):
            with tempfile.TemporaryDirectory() as tmp:
                script = Path(tmp) / "sparkrun"
                script.write_text(
                    "#!/bin/sh\n"
                    f"echo '{status_output}'\n"
                    f"exit {status_rc}\n",
                    encoding="utf-8",
                )
                script.chmod(0o755)
                env = {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"}
                return subprocess.run(
                    ["sh", "-c", command], capture_output=True, text=True, env=env
                )

        # The shape of a real head line: the recipe path under a staged run dir.
        present = (
            "Job: /home/red/.local/share/autofactory-stage/run-b5cc80882212-a2/"
            "recipes/littlecedar/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml  "
            "(tp=4)  [abc123]"
        )
        other_arm = (
            "Job: /home/red/.local/share/autofactory-stage/run-x/recipes/"
            "littlecedar/deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml  [def456]"
        )
        self.assertEqual(run(checks["gone_check"], "no jobs").returncode, 0)
        self.assertNotEqual(run(checks["gone_check"], present).returncode, 0)
        self.assertEqual(run(checks["gone_check"], other_arm).returncode, 0)
        # An unreadable status sweep is not proof the workload is gone.
        self.assertNotEqual(run(checks["gone_check"], "no jobs", 1).returncode, 0)
        self.assertEqual(run(checks["healthy_check"], present).returncode, 0)
        self.assertNotEqual(run(checks["healthy_check"], other_arm).returncode, 0)
        self.assertNotEqual(run(checks["healthy_check"], "no jobs").returncode, 0)

    def test_every_workload_refusal_has_a_named_reason(self) -> None:
        cases = {
            "no-workload": None,
            "unknown-key:port_range": {**WORKLOAD, "port_range": "8000-8010"},
            "bad-kind": {**WORKLOAD, "kind": "process"},
            "no-name": {**WORKLOAD, "name": "  "},
            "no-stop": {k: v for k, v in WORKLOAD.items() if k != "stop"},
            "no-gone-check": {k: v for k, v in WORKLOAD.items() if k != "gone_check"},
            "no-start": {k: v for k, v in WORKLOAD.items() if k != "start"},
            "no-healthy-check": {
                k: v for k, v in WORKLOAD.items() if k != "healthy_check"
            },
            "bad-port": {**WORKLOAD, "port": 70000},
        }
        for reason, spec in cases.items():
            with self.assertRaises(GapValidationError) as caught:
                validate_workload(spec)
            self.assertEqual(caught.exception.reason, reason)


class GapValidationTests(unittest.TestCase):
    def _reason(self, raw: dict[str, object], fence: Lease | None) -> str:
        with self.assertRaises(GapValidationError) as caught:
            validate_gap(
                raw,
                fence=fence,
                workload_spec=None if fence is None else fence.workload_spec,
            )
        return caught.exception.reason

    def test_a_valid_one_time_gap_normalizes(self) -> None:
        fields = validate_gap(_request(), fence=_fence(), workload_spec=WORKLOAD)
        self.assertEqual(fields["weekdays"], ())
        self.assertEqual(fields["reason"], "nightly window")

    def test_a_valid_recurring_gap_normalizes(self) -> None:
        raw = _request(
            weekdays=[0, 2],
            recur_start="09:00",
            recur_end="10:00",
            timezone="UTC",
        )
        fields = validate_gap(raw, fence=_fence(), workload_spec=WORKLOAD)
        self.assertEqual(fields["weekdays"], (0, 2))
        self.assertEqual(fields["timezone"], "UTC")

    def test_every_gap_refusal_has_a_named_reason(self) -> None:
        cases = {
            "fence-missing": (_request(), None),
            "fence-not-a-fence": (_request(), _fence(purpose=LeasePurpose.MANUAL)),
            "fence-released": (_request(), _fence(released_at="2026-01-01T00:00:00Z")),
            "no-workload": (_request(), _fence(workload_spec={})),
            "unknown-key:grace": ({**_request(), "grace": 10}, _fence()),
            "missing-window": (
                {"reason": "r", "creator": "c"},
                _fence(),
            ),
            "bad-window": (_request(start_at="soon"), _fence()),
            "end-not-after-start": (
                _request(start_at=2000.0, end_at=2000.0),
                _fence(),
            ),
            "window-too-short": (
                _request(start_at=1000.0, end_at=1000.0 + GAP_MIN_WINDOW_S - 1),
                _fence(),
            ),
            "incomplete-recurrence": (_request(weekdays=[0]), _fence()),
            "bad-weekday": (
                _request(
                    weekdays=[0, 7],
                    recur_start="09:00",
                    recur_end="10:00",
                    timezone="UTC",
                ),
                _fence(),
            ),
            "bad-time": (
                _request(
                    weekdays=[0],
                    recur_start="09:70",
                    recur_end="10:00",
                    timezone="UTC",
                ),
                _fence(),
            ),
            "bad-timezone": (
                _request(
                    weekdays=[0],
                    recur_start="09:00",
                    recur_end="10:00",
                    timezone="Mars/Olympus",
                ),
                _fence(),
            ),
            "bad-until": (
                _request(
                    weekdays=[0],
                    recur_start="09:00",
                    recur_end="10:00",
                    timezone="UTC",
                    recur_until=500.0,
                ),
                _fence(),
            ),
            "anchor-mismatch": (
                _request(
                    start_at=_ts("2026-01-05T09:00:00"),
                    end_at=_ts("2026-01-05T10:30:00"),
                    weekdays=[1],  # Tuesday, but the anchor is a Monday
                    recur_start="09:00",
                    recur_end="10:30",
                    timezone="UTC",
                ),
                _fence(),
            ),
            "no-reason": (_request(reason=""), _fence()),
            "no-creator": (_request(creator=""), _fence()),
        }
        for reason, (raw, fence) in cases.items():
            with self.subTest(reason=reason):
                self.assertEqual(self._reason(raw, fence), reason)



class RecipeWorkloadTests(unittest.TestCase):
    """A recipe record names the file and its sha256; commands are derived, not stored."""

    REVISION = "a" * 64

    def _spec(self, **overrides):
        return {
            "kind": "sparkrun",
            "name": "@littlecedar/arm",
            "recipe": "recipes/lane/arm.yaml",
            "recipe_revision": self.REVISION,
            "cluster": "WOPR",
            **overrides,
        }

    def test_a_recipe_record_normalizes_to_path_and_revision_only(self) -> None:
        self.assertEqual(validate_workload(self._spec()), self._spec())

    def test_legacy_command_records_stay_byte_identical(self) -> None:
        legacy = dict(WORKLOAD)
        self.assertEqual(validate_workload(dict(legacy)), legacy)

    def test_recipe_refusals_are_stable_codes(self) -> None:
        cases = {
            "recipe-kind": self._spec(kind="container"),
            "recipe-mixed": self._spec(stop="sparkrun stop @littlecedar/arm"),
            "recipe-path": self._spec(recipe="../escape/arm.yaml"),
            "recipe-archived": self._spec(recipe="recipes/attic/arm.yaml"),
        }
        for reason, spec in cases.items():
            with self.assertRaises(GapValidationError) as caught:
                validate_workload(spec)
            self.assertEqual(caught.exception.reason, reason)
        with self.assertRaises(GapValidationError) as caught:
            validate_workload(self._spec(recipe_revision="not-a-digest"))
        self.assertEqual(caught.exception.reason, "recipe-path")
        with self.assertRaises(GapValidationError) as caught:
            validate_workload({"kind": "sparkrun", "name": "x", "recipe": "recipes/l/x.yaml"})
        self.assertEqual(caught.exception.reason, "recipe-path")

    def test_a_recipe_without_a_cluster_is_refused(self) -> None:
        spec = self._spec()
        del spec["cluster"]
        with self.assertRaises(GapValidationError) as caught:
            validate_workload(spec)
        self.assertEqual(caught.exception.reason, "cluster-missing")
        with self.assertRaises(GapValidationError) as caught:
            validate_workload(self._spec(cluster="two words"))
        self.assertEqual(caught.exception.reason, "bad-cluster")
        with self.assertRaises(GapValidationError) as caught:
            validate_workload({"kind": "container", "name": "x", "cluster": "WOPR", **WORKLOAD})
        self.assertEqual(caught.exception.reason, "recipe-mixed")

    def test_removal_needs_confirmation_from_owned_rows(self) -> None:
        recipe_fence = Lease(
            id="f1",
            item_id=None,
            holder="op",
            purpose=LeasePurpose.FENCE,
            node_ids=("node-30",),
            permanent=True,
            workload="@littlecedar/arm",
            workload_spec=self._spec(),
        )
        self.assertTrue(fence_removal_needs_confirmation(recipe_fence, []))

        plain = Lease(
            id="f2",
            item_id=None,
            holder="op",
            purpose=LeasePurpose.FENCE,
            node_ids=("node-30",),
            permanent=True,
            workload="production-serve",
            workload_spec=dict(WORKLOAD),
        )
        self.assertFalse(fence_removal_needs_confirmation(plain, []))
        gap = Gap(
            id="g1",
            fence_lease_id="f2",
            start_at=1000.0,
            end_at=1600.0,
            reason="window",
            creator="op",
        )
        self.assertTrue(fence_removal_needs_confirmation(plain, [gap]))
        cancelled = Gap(
            id="g2",
            fence_lease_id="f2",
            start_at=1000.0,
            end_at=1600.0,
            reason="window",
            creator="op",
            cancelled_at="2026-12-12T00:00:00Z",
        )
        self.assertFalse(fence_removal_needs_confirmation(plain, [cancelled]))


if __name__ == "__main__":
    unittest.main()

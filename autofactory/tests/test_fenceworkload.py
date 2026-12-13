"""The fence recipe surface: sparkrun's catalog, path mapping, and the cutover gate."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from autofactory import fenceworkload
from autofactory.fenceworkload import (
    CATALOG_ARGV,
    CUTOVER_GATE_TEXT,
    CatalogError,
    RecipeGate,
    derive_workload,
    pending_cutover,
    recipe_sha256,
    recipe_status,
    recipe_status_view,
    sparkrun_catalog,
)

CLONE = "/home/op/.cache/sparkrun/registries/littlecedar"


def summary(
    name: str,
    file: str,
    path: str,
    *,
    model: str = "org/model",
    runtime: str = "sglang",
    min_nodes: int = 1,
    tp: int = 1,
) -> dict:
    return {
        "name": name,
        "file": file,
        "path": path,
        "model": model,
        "description": f"{name} description",
        "runtime": runtime,
        "min_nodes": min_nodes,
        "tp": tp,
        "gpu_mem": "",
        "registry": "littlecedar",
    }


class CatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        (self.root / "recipes" / "lane").mkdir(parents=True)
        fenceworkload.clear_catalog_cache()

    def tearDown(self) -> None:
        fenceworkload.clear_catalog_cache()
        self._td.cleanup()

    def _write(self, rel: str, payload: bytes = b"name: arm\n") -> str:
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return rel

    def _runner(self, rows: list[dict], *, rc: int = 0, stderr: str = ""):
        calls: list[tuple[tuple[str, ...], Path]] = []

        def run(argv, cwd):
            calls.append((tuple(argv), Path(cwd)))
            return rc, json.dumps(rows), stderr

        run.calls = calls  # type: ignore[attr-defined]
        return run

    def test_the_listing_uses_sparkruns_own_argv(self) -> None:
        self._write("recipes/lane/arm.yaml")
        runner = self._runner(
            [summary("@littlecedar/arm", "arm", f"{CLONE}/recipes/lane/arm.yaml")]
        )
        entries = sparkrun_catalog(self.root, runner=runner)
        self.assertEqual(runner.calls[0][0], ("sparkrun", *CATALOG_ARGV))
        self.assertEqual(runner.calls[0][1], self.root)
        self.assertEqual([entry.name for entry in entries], ["@littlecedar/arm"])
        self.assertEqual(entries[0].path, "recipes/lane/arm.yaml")

    def test_hidden_and_foreign_names_never_reach_the_menu(self) -> None:
        self._write("recipes/lane/arm.yaml")
        self._write("recipes/lane/zz-hidden.yaml")
        runner = self._runner(
            [
                summary("@littlecedar/arm", "arm", f"{CLONE}/recipes/lane/arm.yaml"),
                summary(
                    "@littlecedar/zz-hidden",
                    "zz-hidden",
                    f"{CLONE}/recipes/lane/zz-hidden.yaml",
                ),
                summary("@other/arm", "arm", f"{CLONE}/recipes/lane/arm.yaml"),
            ]
        )
        names = [entry.name for entry in sparkrun_catalog(self.root, runner=runner)]
        self.assertEqual(names, ["@littlecedar/arm"])

    def test_an_entry_missing_from_the_tree_is_dropped(self) -> None:
        self._write("recipes/lane/here.yaml")
        runner = self._runner(
            [
                summary("@littlecedar/here", "here", f"{CLONE}/recipes/lane/here.yaml"),
                summary("@littlecedar/gone", "gone", f"{CLONE}/recipes/lane/gone.yaml"),
            ]
        )
        names = [entry.name for entry in sparkrun_catalog(self.root, runner=runner)]
        self.assertEqual(names, ["@littlecedar/here"])

    def test_an_unmappable_clone_path_refuses_the_whole_menu(self) -> None:
        self._write("recipes/lane/arm.yaml")
        runner = self._runner(
            [summary("@littlecedar/arm", "arm", "/somewhere/else/arm.yaml")]
        )
        with self.assertRaises(CatalogError) as caught:
            sparkrun_catalog(self.root, runner=runner)
        self.assertIn("outside the littlecedar clone", str(caught.exception))

    def test_a_failed_listing_surfaces_sparkruns_stderr(self) -> None:
        runner = self._runner([], rc=2, stderr="registry littlecedar is not configured")
        with self.assertRaises(CatalogError) as caught:
            sparkrun_catalog(self.root, runner=runner)
        self.assertIn("exited 2", str(caught.exception))
        self.assertIn("not configured", str(caught.exception))

    def test_bad_json_and_an_empty_menu_refuse(self) -> None:
        def bad_json(argv, cwd):
            return 0, "not json", ""

        with self.assertRaises(CatalogError):
            sparkrun_catalog(self.root, runner=bad_json)
        with self.assertRaises(CatalogError) as caught:
            sparkrun_catalog(self.root, runner=self._runner([]))
        self.assertIn("no shipped arm", str(caught.exception))

    def test_success_is_cached_and_failures_are_not(self) -> None:
        self._write("recipes/lane/arm.yaml")
        good = self._runner(
            [summary("@littlecedar/arm", "arm", f"{CLONE}/recipes/lane/arm.yaml")]
        )
        sparkrun_catalog(self.root, runner=good)
        sparkrun_catalog(self.root, runner=good)
        self.assertEqual(len(good.calls), 1)
        sparkrun_catalog(self.root, runner=good, refresh=True)
        self.assertEqual(len(good.calls), 2)

        fenceworkload.clear_catalog_cache()
        failing = self._runner([], rc=1, stderr="boom")
        with self.assertRaises(CatalogError):
            sparkrun_catalog(self.root, runner=failing)
        with self.assertRaises(CatalogError):
            sparkrun_catalog(self.root, runner=failing)
        self.assertEqual(len(failing.calls), 2, "a failure is never cached")


class RecipeStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        (self.root / "recipes" / "lane").mkdir(parents=True)
        self.path = "recipes/lane/arm.yaml"
        self.payload = b"name: arm\ncontainers:\n- image: x@sha256:abc\n"
        (self.root / self.path).write_bytes(self.payload)
        self.spec = {
            "kind": "sparkrun",
            "name": "@littlecedar/arm",
            "recipe": self.path,
            "recipe_revision": hashlib.sha256(self.payload).hexdigest(),
            "cluster": "WOPR",
        }

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_a_matching_tree_resolves(self) -> None:
        state = recipe_status(self.root, self.spec)
        self.assertEqual(state.path, self.path)
        self.assertEqual(state.revision, self.spec["recipe_revision"])
        self.assertEqual(recipe_sha256(self.root, self.path), state.revision)

    def test_a_repinned_recipe_raises_the_exact_gate_text(self) -> None:
        (self.root / self.path).write_bytes(self.payload + b"# repinned\n")
        with self.assertRaises(RecipeGate) as caught:
            recipe_status(self.root, self.spec)
        self.assertEqual(str(caught.exception), CUTOVER_GATE_TEXT)
        view = recipe_status_view(self.root, self.spec)
        assert view is not None
        self.assertFalse(view["ok"])
        self.assertEqual(view["gate"], CUTOVER_GATE_TEXT)
        self.assertIn("recorded", view["detail"])

    def test_missing_and_archived_paths_gate(self) -> None:
        missing = dict(self.spec, recipe="recipes/lane/gone.yaml")
        with self.assertRaises(RecipeGate) as caught:
            recipe_status(self.root, missing)
        self.assertIn("missing", caught.exception.detail)
        archived = dict(self.spec, recipe="attic/lane/arm.yaml")
        with self.assertRaises(RecipeGate) as caught:
            recipe_status(self.root, archived)
        self.assertIn("recipe-archived", caught.exception.detail)

    def test_a_command_shaped_record_has_no_status(self) -> None:
        self.assertIsNone(
            recipe_status_view(
                self.root, {"kind": "container", "name": "x", "stop": "s"}
            )
        )

    def test_derive_names_the_ref_and_the_fence_hosts(self) -> None:
        derived = derive_workload(self.root, self.spec, hosts=["198.51.100.30", "198.51.100.31"])
        self.assertEqual(derived["name"], "@littlecedar/arm")
        self.assertEqual(
            derived["stop"],
            "sparkrun stop @littlecedar/arm -H 198.51.100.30,198.51.100.31 --cluster WOPR",
        )
        self.assertEqual(
            derived["start"],
            "sparkrun run @littlecedar/arm -H 198.51.100.30,198.51.100.31 --cluster WOPR",
        )
        self.assertIn("/arm.yaml", derived["healthy_check"])
        self.assertIn("exit 1", derived["gone_check"])
        self.assertEqual(derived["recipe"], self.path)

    def test_a_recorded_port_derives_the_endpoint_checks(self) -> None:
        spec = dict(self.spec, port=8000)
        derived = derive_workload(self.root, spec, hosts=["198.51.100.30", "198.51.100.31"])
        endpoint = "http://198.51.100.30:8000/v1/models"
        self.assertEqual(derived["healthy_check"], f"curl -fsS --max-time 5 {endpoint}")
        self.assertEqual(
            derived["gone_check"],
            f"curl -fsS --max-time 5 {endpoint} && printf 'endpoint answers\\n'; exit 0",
        )
        self.assertEqual(derived["port"], 8000)
        lone = derive_workload(self.root, spec)
        self.assertIn("http://127.0.0.1:8000/v1/models", lone["healthy_check"])

    def test_a_matching_tree_without_a_port_is_the_same_workload_as_before(self) -> None:
        """Golden: the status checks are unchanged when no port is recorded."""
        self.assertEqual(
            derive_workload(self.root, self.spec, hosts=["198.51.100.30", "198.51.100.31"]),
            {
                "kind": "sparkrun",
                "name": "@littlecedar/arm",
                "stop": "sparkrun stop @littlecedar/arm -H 198.51.100.30,198.51.100.31 --cluster WOPR",
                "start": "sparkrun run @littlecedar/arm -H 198.51.100.30,198.51.100.31 --cluster WOPR",
                "gone_check": (
                    'out=$(sparkrun status) || exit 1; printf "%s\\n" "$out" '
                    "| grep -qF -- /lane/arm.yaml && exit 1; exit 0"
                ),
                "healthy_check": "sparkrun status | grep -qF -- /lane/arm.yaml",
                "recipe": self.path,
                "recipe_revision": self.spec["recipe_revision"],
                "cluster": "WOPR",
            },
        )

    def test_a_same_basename_arm_in_another_lane_does_not_match(self) -> None:
        other = "recipes/other/arm.yaml"
        (self.root / "recipes" / "other").mkdir(parents=True)
        (self.root / other).write_bytes(self.payload)
        derived = derive_workload(self.root, self.spec)
        self.assertIn("/lane/arm.yaml", derived["healthy_check"])
        self.assertNotIn("/other/arm.yaml", derived["healthy_check"])
        self.assertIn("/lane/arm.yaml", derived["gone_check"])

    def test_pending_cutover_names_the_approved_revision(self) -> None:
        row = pending_cutover(self.path, "a" * 64, "WOPR")
        self.assertEqual(row["apply"], "next_gap")
        self.assertEqual(row["recipe_revision"], "a" * 64)
        self.assertEqual(row["cluster"], "WOPR")

    def test_a_recipe_without_a_cluster_cannot_derive_a_launch(self) -> None:
        spec = dict(self.spec)
        del spec["cluster"]
        with self.assertRaises(RecipeGate) as caught:
            derive_workload(self.root, spec, hosts=["198.51.100.30"])
        self.assertIn("cluster-missing", caught.exception.detail)


if __name__ == "__main__":
    unittest.main()

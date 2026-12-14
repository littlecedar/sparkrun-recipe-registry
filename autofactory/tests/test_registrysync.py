"""``registry_sync``: real clones, the shallow ladder, refusals, and the gate.

Every sync case runs against a throwaway bare remote plus real clones under a
scratch ``SPARKRUN_CACHE_DIR``, so the fetch/merge paths are exercised for real
and no network is touched.  Each refusal asserts HEAD and the worktree are
byte-for-byte what they were before the run.  The carrying proof runs against a
fake head whose answers are scripted command by command.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from autofactory.config import RegistrySyncConfig, load_app_config
from autofactory.db import FactoryDB
from autofactory.models import ConfigError
from autofactory.registrysync import (
    CloneTarget,
    ensure_current,
    fence_recipe_ref,
    latest_sync_fact,
    local_clone_path,
    local_target,
    recipe_carrying_proof,
    run_registry_sync,
)
from autofactory.scheduled import ScheduledContext
from autofactory.ssh import SSHResult
from tests.support import make_test_fleet_config

IDENTITY = {
    "GIT_AUTHOR_NAME": "registry-sync-test",
    "GIT_AUTHOR_EMAIL": "registry-sync@test.invalid",
    "GIT_COMMITTER_NAME": "registry-sync-test",
    "GIT_COMMITTER_EMAIL": "registry-sync@test.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env={**os.environ, **IDENTITY},
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


def _probe(state: str, *, path: str = "/home/op/.cache/sparkrun/registries/littlecedar",
           branch: str = "main", head: str = "a" * 40, dirty: int = 0,
           sparkrun: bool = True) -> str:
    return (
        "__REGISTRY_SYNC__\n"
        f"state={state}\npath={path}\n"
        f"sparkrun={'yes' if sparkrun else 'no'}\n"
        f"branch={branch}\nhead={head}\ndirty={dirty}\nfirst=\n"
    )


class SyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        root = Path(self._td.name)
        self.root = root
        self.remote = root / "remote.git"
        self.remote.mkdir()
        git(self.remote, "init", "-q", "--bare", "-b", "main")

        self.seed = root / "seed"
        self.seed.mkdir()
        git(self.seed, "init", "-q", "-b", "main")
        (self.seed / "a.txt").write_text("one\n", encoding="utf-8")
        git(self.seed, "add", "a.txt")
        git(self.seed, "commit", "-q", "-m", "one")
        git(self.seed, "remote", "add", "origin", str(self.remote))
        git(self.seed, "push", "-q", "-u", "origin", "main")

        self.cache = root / "cache"
        self.clone = self.cache / "registries" / "littlecedar"
        git(root, "clone", "-q", str(self.remote), str(self.clone))
        env = mock.patch.dict(os.environ, {"SPARKRUN_CACHE_DIR": str(self.cache)})
        env.start()
        self.addCleanup(env.stop)

    def _advance(self, text: str) -> str:
        (self.seed / "a.txt").write_text(text, encoding="utf-8")
        git(self.seed, "commit", "-q", "-am", f"seed: {text}")
        git(self.seed, "push", "-q", "origin", "main")
        return git(self.seed, "rev-parse", "HEAD")

    def _head(self) -> str:
        return git(self.clone, "rev-parse", "HEAD")

    def _status(self) -> str:
        return git(self.clone, "status", "--porcelain")

    def test_clean_and_behind_fast_forwards(self) -> None:
        tip = self._advance("two\n")

        fact = ensure_current(local_target("littlecedar"))

        self.assertEqual(fact["outcome"], "ok")
        self.assertIn("fast-forwarded", fact["detail"])
        self.assertEqual((fact["head"], fact["origin"]), (tip, tip))
        self.assertEqual(fact["behind_by"], 1)
        self.assertEqual(self._head(), tip)
        self.assertEqual((self.clone / "a.txt").read_text(encoding="utf-8"), "two\n")

    def test_already_current_is_in_sync(self) -> None:
        fact = ensure_current(local_target("littlecedar"))

        self.assertEqual(fact["outcome"], "in_sync")
        self.assertEqual(fact["head"], self._head())

    def test_a_shallow_clone_deepens_and_fast_forwards(self) -> None:
        shutil.rmtree(self.clone)
        git(self.root, "clone", "-q", "--depth", "1", f"file://{self.remote}", str(self.clone))
        self.assertEqual(git(self.clone, "rev-parse", "--is-shallow-repository"), "true")
        self._advance("two\n")
        tip = self._advance("three\n")

        fact = ensure_current(local_target("littlecedar"))

        self.assertEqual(fact["outcome"], "ok", fact["detail"])
        self.assertEqual(self._head(), tip)
        self.assertEqual((self.clone / "a.txt").read_text(encoding="utf-8"), "three\n")

    def test_a_local_commit_on_a_shallow_clone_refuses_diverged_unchanged(self) -> None:
        shutil.rmtree(self.clone)
        git(self.root, "clone", "-q", "--depth", "1", f"file://{self.remote}", str(self.clone))
        (self.clone / "local.txt").write_text("mine\n", encoding="utf-8")
        git(self.clone, "add", "local.txt")
        git(self.clone, "commit", "-q", "-m", "local work")
        local_sha = self._head()
        before = self._status()
        self._advance("remote\n")

        fact = ensure_current(local_target("littlecedar"))

        self.assertEqual(fact["outcome"], "refused")
        self.assertIn("diverged:", fact["detail"])
        self.assertIn(local_sha, fact["detail"])
        self.assertIn("ahead=1", fact["detail"])
        self.assertEqual(self._head(), local_sha)
        self.assertEqual(self._status(), before)

    def test_dirty_clone_refuses_and_changes_nothing(self) -> None:
        (self.clone / "a.txt").write_text("dirty\n", encoding="utf-8")
        before_head, before_status = self._head(), self._status()
        self._advance("remote\n")

        fact = ensure_current(local_target("littlecedar"))

        self.assertEqual(fact["outcome"], "refused")
        self.assertTrue(fact["detail"].startswith("dirty:"), fact["detail"])
        self.assertEqual((self._head(), self._status()), (before_head, before_status))

    def test_detached_head_refuses_and_changes_nothing(self) -> None:
        git(self.clone, "checkout", "-q", "--detach", "HEAD")
        detached = self._head()
        before_status = self._status()
        self._advance("remote\n")

        fact = ensure_current(local_target("littlecedar"))

        self.assertEqual(fact["outcome"], "refused")
        self.assertEqual(fact["detail"], f"detached:{detached[:12]}")
        self.assertEqual(self._head(), detached)
        self.assertEqual(self._status(), before_status)

    def test_clean_off_branch_is_restored_and_fast_forwarded(self) -> None:
        git(self.clone, "switch", "-q", "-c", "feature/x")
        tip = self._advance("two\n")

        fact = ensure_current(local_target("littlecedar"))

        self.assertEqual(fact["outcome"], "ok")
        self.assertTrue(fact["detail"].startswith("restored-from:feature/x@"), fact["detail"])
        self.assertEqual(git(self.clone, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(self._head(), tip)

    def test_absent_clone_is_created_through_sparkrun(self) -> None:
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "sparkrun"
        stub.write_text(
            "#!/bin/sh\n"
            f"mkdir -p {self.cache / 'registries'}\n"
            f"git clone -q --depth 1 file://{self.remote} {self.clone}\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        shutil.rmtree(self.clone)
        self.assertFalse((self.clone / ".git").exists())

        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
            fact = ensure_current(local_target("littlecedar"))

        self.assertEqual(fact["outcome"], "in_sync", fact["detail"])
        self.assertEqual(self._head(), git(self.seed, "rev-parse", "HEAD"))
        self.assertTrue((self.clone / "a.txt").is_file())

    def test_unknown_registry_is_a_per_target_failure(self) -> None:
        def run(command: str, timeout: float) -> SSHResult:
            if "__REGISTRY_SYNC__" in command:
                return SSHResult("localhost", command, 0, _probe("absent", path="/nope"), "")
            return SSHResult("localhost", command, 1, "", "Error: Registry 'nope' not found")

        target = CloneTarget(
            registry="nope", kind="local", host="localhost", env_prefix="", run=run
        )

        fact = ensure_current(target)

        self.assertEqual(fact["outcome"], "failed")
        self.assertEqual(fact["detail"], "unknown-registry:nope@localhost")


class PassTests(unittest.TestCase):
    """One handler pass: one fact, the worst outcome, and the detail per target."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        root = Path(self._td.name)
        self.root = root
        self.remote = root / "remote.git"
        self.remote.mkdir()
        git(self.remote, "init", "-q", "--bare", "-b", "main")
        self.seed = root / "seed"
        self.seed.mkdir()
        git(self.seed, "init", "-q", "-b", "main")
        (self.seed / "a.txt").write_text("one\n", encoding="utf-8")
        git(self.seed, "add", "a.txt")
        git(self.seed, "commit", "-q", "-m", "one")
        git(self.seed, "remote", "add", "origin", str(self.remote))
        git(self.seed, "push", "-q", "-u", "origin", "main")
        self.cache = root / "cache"
        git(root, "clone", "-q", str(self.remote), str(self.cache / "registries" / "littlecedar"))
        (self.cache / "registries" / "bad" / ".git").mkdir(parents=True)
        env = mock.patch.dict(os.environ, {"SPARKRUN_CACHE_DIR": str(self.cache)})
        env.start()
        self.addCleanup(env.stop)
        self.db = FactoryDB(root / "factory.db")
        self.db.initialize()
        self.addCleanup(self.db.close)

    def _ctx(self, **kwargs: object) -> ScheduledContext:
        fields = {
            "db": self.db,
            "state_dir": self.root,
            "repo_dir": None,
            "remote": "origin",
            "base_branch": "main",
            "deployed_head": "",
            "origin_tip": lambda: "",
            "worktree": lambda: {},
            "registry_sync": RegistrySyncConfig(registries=("littlecedar", "bad")),
            "cfg": types.SimpleNamespace(fleet=make_test_fleet_config()),
        }
        fields.update(kwargs)
        return ScheduledContext(**fields)  # type: ignore[arg-type]

    def test_one_pass_records_one_fact_and_the_worst_outcome(self) -> None:
        (self.seed / "a.txt").write_text("two\n", encoding="utf-8")
        git(self.seed, "commit", "-q", "-am", "two")
        git(self.seed, "push", "-q", "origin", "main")

        result = run_registry_sync(self._ctx())

        self.assertEqual(result.outcome, "failed")
        self.assertIn("local:littlecedar@localhost ok", result.detail)
        self.assertIn("local:bad@localhost failed", result.detail)
        events = self.db.list_recent_events(
            entity_type="scheduled_task",
            entity_id="registry_sync",
            event_type="registry_sync.synced",
        )
        self.assertEqual(len(events), 1)
        targets = events[0].payload["targets"]
        self.assertEqual(
            {(t["registry"], t["kind"], t["outcome"]) for t in targets},
            {("littlecedar", "local", "ok"), ("bad", "local", "failed")},
        )
        self.assertEqual(latest_sync_fact(self.db), events[0].payload)

    def test_no_config_or_fleet_is_a_stable_refusal(self) -> None:
        no_config = run_registry_sync(self._ctx(registry_sync=None))
        self.assertEqual(no_config.outcome, "failed")
        self.assertTrue(no_config.detail.startswith("no-config:"), no_config.detail)

        no_fleet = run_registry_sync(self._ctx(cfg=None))
        self.assertEqual(no_fleet.outcome, "failed")
        self.assertTrue(no_fleet.detail.startswith("no-fleet:"), no_fleet.detail)


class ConfigTests(unittest.TestCase):
    def _load(self, registry_sync: str) -> RegistrySyncConfig:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        repo = root / "repo"
        repo.mkdir()
        path = root / "config.toml"
        path.write_text(
            f'[paths]\nrepo_dir = "{repo.as_posix()}"\n'
            f'state_dir = "{(root / "state").as_posix()}"\n{registry_sync}',
            encoding="utf-8",
        )
        return load_app_config(path).registry_sync

    def test_defaults_keep_the_one_registry_warm(self) -> None:
        cfg = self._load("")

        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.registries, ("littlecedar",))
        self.assertEqual(cfg.branch, "main")
        self.assertEqual(cfg.interval_s, 600)

    def test_list_is_deduped_preserving_order(self) -> None:
        cfg = self._load(
            '[registry_sync]\nenabled = false\nregistries = ["beta", "alpha", "beta"]\n'
            'branch = "trunk"\ninterval_s = 120\n'
        )

        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.registries, ("beta", "alpha"))
        self.assertEqual(cfg.branch, "trunk")
        self.assertEqual(cfg.interval_s, 120)

    def test_an_empty_list_is_a_config_error(self) -> None:
        with self.assertRaisesRegex(ConfigError, "non-empty list"):
            self._load("[registry_sync]\nregistries = []\n")

    def test_an_impossible_name_is_a_config_error(self) -> None:
        with self.assertRaisesRegex(ConfigError, "not a registry name"):
            self._load('[registry_sync]\nregistries = ["../escape"]\n')

    def test_an_unknown_but_well_formed_name_is_not_a_load_error(self) -> None:
        # Existence lives in the head's remote registries.yaml, not here.
        cfg = self._load('[registry_sync]\nregistries = ["not-installed-yet"]\n')

        self.assertEqual(cfg.registries, ("not-installed-yet",))

    def test_unknown_key_refused(self) -> None:
        with self.assertRaisesRegex(ConfigError, "unknown key"):
            self._load("[registry_sync]\ntypo = 1\n")

    def test_interval_floor_refused(self) -> None:
        with self.assertRaisesRegex(ConfigError, ">= 60"):
            self._load("[registry_sync]\ninterval_s = 5\n")


class _HeadTransport:
    """A scripted head: one answer per proof command, and a call log."""

    def __init__(
        self,
        *,
        probe: SSHResult | str,
        listing: SSHResult | str = "[]",
        sha: SSHResult | str = "",
    ) -> None:
        self.fleet_config = make_test_fleet_config()
        self.commands: list[str] = []
        self._probe = probe
        self._listing = listing
        self._sha = sha

    @staticmethod
    def _result(command: str, answer: SSHResult | str) -> SSHResult:
        if isinstance(answer, SSHResult):
            return answer
        return SSHResult("198.51.100.30", command, 0, answer, "")

    def run_head(
        self, command: str, *, timeout: float = 60.0, stdin_text: str | None = None
    ) -> SSHResult:
        self.commands.append(command)
        if "__REGISTRY_SYNC__" in command:
            return self._result(command, self._probe)
        if "sparkrun list" in command:
            return self._result(command, self._listing)
        if "sha256sum" in command:
            return self._result(command, self._sha)
        return SSHResult("198.51.100.30", command, 0, "", "")


CLONE = "/home/red/.cache/sparkrun/registries/littlecedar"
REF = "@littlecedar/deepseek-v4.1-flash-knapcio-tp4-1m-sglang"
RECIPE = f"{CLONE}/recipes/ds4/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml"
SHA = "1" * 64
OTHER = "2" * 64


def _listing(*entries: dict[str, str]) -> str:
    return json.dumps(list(entries))


class ProofTests(unittest.TestCase):
    def test_carried_recipe_proves_the_recorded_revision(self) -> None:
        transport = _HeadTransport(
            probe=_probe("present", path=CLONE),
            listing=_listing({"name": REF, "path": RECIPE}),
            sha=f"{SHA}  {RECIPE}\n",
        )

        proof = recipe_carrying_proof(transport, REF, SHA)

        self.assertTrue(proof.ok, proof.detail)
        self.assertEqual(proof.outcome, "carried")
        self.assertEqual((proof.path, proof.recorded, proof.found), (RECIPE, SHA, SHA))
        self.assertEqual(len(transport.commands), 3)

    def test_a_prefixed_recorded_revision_is_accepted(self) -> None:
        transport = _HeadTransport(
            probe=_probe("present", path=CLONE),
            listing=_listing({"name": REF, "path": RECIPE}),
            sha=f"{SHA}  {RECIPE}\n",
        )

        self.assertTrue(recipe_carrying_proof(transport, REF, f"sha256:{SHA}").ok)

    def test_absent_recipe_refuses(self) -> None:
        transport = _HeadTransport(probe=_probe("present", path=CLONE), listing="[]")

        proof = recipe_carrying_proof(transport, REF, SHA)

        self.assertEqual(proof.outcome, "recipe-absent")

    def test_a_listing_outside_the_clone_refuses(self) -> None:
        transport = _HeadTransport(
            probe=_probe("present", path=CLONE),
            listing=_listing({"name": REF, "path": f"/tmp/{REF.rsplit('/', 1)[-1]}.yaml"}),
        )

        self.assertEqual(recipe_carrying_proof(transport, REF, SHA).outcome, "recipe-absent")

    def test_two_exact_names_refuse_ambiguous(self) -> None:
        transport = _HeadTransport(
            probe=_probe("present", path=CLONE),
            listing=_listing(
                {"name": REF, "path": RECIPE},
                {"name": REF, "path": f"{CLONE}/elsewhere/x.yaml"},
            ),
        )

        self.assertEqual(recipe_carrying_proof(transport, REF, SHA).outcome, "recipe-ambiguous")

    def test_a_missing_revision_refuses_without_touching_the_head(self) -> None:
        transport = _HeadTransport(probe=_probe("present", path=CLONE))

        proof = recipe_carrying_proof(transport, REF, "")

        self.assertEqual(proof.outcome, "recipe-revision-missing")
        self.assertEqual(transport.commands, [])

    def test_a_mismatched_revision_names_both_shas(self) -> None:
        transport = _HeadTransport(
            probe=_probe("present", path=CLONE),
            listing=_listing({"name": REF, "path": RECIPE}),
            sha=f"{OTHER}  {RECIPE}\n",
        )

        proof = recipe_carrying_proof(transport, REF, SHA)

        self.assertEqual(proof.outcome, "recipe-revision-mismatch")
        self.assertIn(f"recorded=sha256:{SHA[:16]}", proof.detail)
        self.assertIn(f"found=sha256:{OTHER[:16]}", proof.detail)
        self.assertEqual(proof.path, RECIPE)
        self.assertEqual((proof.recorded, proof.found), (SHA, OTHER))

    def test_an_absent_clone_refuses_before_the_listing(self) -> None:
        transport = _HeadTransport(probe=_probe("absent", path=CLONE))

        proof = recipe_carrying_proof(transport, REF, SHA)

        self.assertEqual(proof.outcome, "registry-clone-unreadable")
        self.assertEqual(len(transport.commands), 1)

    def test_an_unreachable_head_refuses(self) -> None:
        transport = _HeadTransport(
            probe=SSHResult(
                "198.51.100.30", "probe", None, "", "",
                transport_error="ssh: connect to host timed out",
            )
        )

        proof = recipe_carrying_proof(transport, REF, SHA)

        self.assertEqual(proof.outcome, "registry-clone-unreadable")
        self.assertIn("timed out", proof.detail)

    def test_sparkrun_absent_from_the_start_path_refuses(self) -> None:
        transport = _HeadTransport(
            probe=_probe("present", path=CLONE, sparkrun=False)
        )

        proof = recipe_carrying_proof(transport, REF, SHA)

        self.assertEqual(proof.outcome, "registry-clone-unreadable")
        self.assertIn("PATH", proof.detail)
        self.assertEqual(len(transport.commands), 1)

    def test_a_failed_listing_refuses(self) -> None:
        transport = _HeadTransport(
            probe=_probe("present", path=CLONE),
            listing=SSHResult("198.51.100.30", "list", 1, "", "Error: boom"),
        )

        proof = recipe_carrying_proof(transport, REF, SHA)

        self.assertEqual(proof.outcome, "registry-clone-unreadable")
        self.assertIn("boom", proof.detail)


class FenceRefTests(unittest.TestCase):
    def test_a_ref_name_resolves(self) -> None:
        self.assertEqual(fence_recipe_ref({"kind": "sparkrun", "name": REF}), REF)

    def test_a_t251_recipe_path_resolves_to_its_ref(self) -> None:
        spec = {"kind": "sparkrun", "recipe": "recipes/ds4/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml"}

        self.assertEqual(fence_recipe_ref(spec), REF)

    def test_a_ref_recipe_resolves_as_is(self) -> None:
        self.assertEqual(
            fence_recipe_ref({"kind": "sparkrun", "recipe": REF}), REF
        )

    def test_a_start_command_names_the_ref(self) -> None:
        spec = {"kind": "sparkrun", "name": "bare-task", "start": f"sparkrun run {REF} -H a"}

        self.assertEqual(fence_recipe_ref(spec), REF)

    def test_no_ref_resolves_empty(self) -> None:
        self.assertEqual(
            fence_recipe_ref({"kind": "sparkrun", "name": "bare-task"}), ""
        )


if __name__ == "__main__":
    unittest.main()

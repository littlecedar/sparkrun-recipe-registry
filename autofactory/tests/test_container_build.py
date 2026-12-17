"""Executable container builds: command, digest, pin, visibility, anonymous gate, reuse."""

from __future__ import annotations

import json
from pathlib import Path
import shlex
import time
import tempfile
import unittest

from autofactory import containerbuild as cb
from autofactory.containerbuild import (
    BuildSpec,
    ContainerBuildError,
    ContainerImageBuilder,
    GHCR_HOST,
    HttpResponse,
    ImageRef,
    RegistryClient,
    discover_registry,
    docker_build_command,
    packages_referenced_in_tree,
    parse_image_ref,
    pin_image_reference,
)
from autofactory.db import FactoryDB
from autofactory.leases import LeaseManager
from autofactory.models import (
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    LeasePurpose,
    Stage,
)
from autofactory.ssh import SSHResult
from tests.support import FakeSSHTransport, make_test_fleet_config

DIGEST = "sha256:" + "a" * 64
OLD_DIGEST = "sha256:" + "b" * 64
PACKAGE = "littlecedar-vllm"
TAG = "kolibri11-0.33.0-aa2.0.0-sm121"
DOCKERFILE = "recipes/explore/Dockerfile.kolibri-1.1-vllm"
RECIPE = "recipes/explore/kolibri-1.1-fp8-vllm.yaml"


def _requirement(**overrides):
    base = {
        "kind": "build",
        "package": PACKAGE,
        "dockerfile": DOCKERFILE,
        "tag": TAG,
        "recipe_path": RECIPE,
        "summary": "build the sm_121 image",
    }
    base.update(overrides)
    return base


class FakeRegistry:
    """The registry surface the builder reads, with a visibility flip the fake gh applies."""

    def __init__(self, tags=None, *, public=False):
        self.tags_by_package = {PACKAGE: dict(tags or {})}
        self.public_now = public
        self.calls: list[str] = []

    def tags(self, org, package):
        self.calls.append(f"tags:{package}")
        return dict(self.tags_by_package.get(package, {})), ""

    def public(self, ref):
        self.calls.append(f"public:{ref.ref}")
        return self.public_now, "" if self.public_now else "anonymous pull token answered 403"

    def digest(self, org, package, tag, token=""):
        return self.tags_by_package.get(package, {}).get(tag, "")


class FakeRunner:
    def __init__(self, *, returncode=0, stderr="", on_call=None):
        self.returncode = returncode
        self.stderr = stderr
        self.calls: list[list[str]] = []
        self.on_call = on_call

    def __call__(self, argv, timeout=60.0):
        self.calls.append(list(argv))
        if self.on_call is not None:
            self.on_call(list(argv))
        return type(
            "Result",
            (),
            {
                "returncode": self.returncode,
                "stdout": "",
                "stderr": self.stderr,
            },
        )()


class FakeWorkspace:
    def __init__(self, path: Path):
        self.path = path
        self.commits: list[tuple[list[str], str]] = []
        self.cleaned = False

    def cleanup(self):
        self.cleaned = True

    def commit_and_push(self, *, paths, message):
        self.commits.append((list(paths), message))
        return "c" * 40


class BuilderHarness(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.fleet = make_test_fleet_config()
        self.db.sync_nodes_from_fleet(self.fleet)
        self.transport = FakeSSHTransport(self.fleet)
        self.registry = FakeRegistry()
        self.gh = FakeRunner(on_call=self._visibility_flip)
        self.item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Kolibri sm_121 image",
            recipe_path=RECIPE,
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.RUNNING,
        )
        self.source = self.root / "checkout"
        (self.source / "recipes/explore").mkdir(parents=True)
        (self.source / DOCKERFILE).write_text("FROM scratch\n", encoding="utf-8")
        (self.source / RECIPE).write_text(
            f"recipe_version: \"2\"\ncontainer: ghcr.io/littlecedar/{PACKAGE}:{TAG}@{OLD_DIGEST}\n",
            encoding="utf-8",
        )
        self._handlers()

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def _visibility_flip(self, argv):
        if "PATCH" in argv:
            self.registry.public_now = True

    def _handlers(self) -> None:
        def handler(node, command, stdin):
            if "df -Pk" in command:
                return SSHResult(node.host, command, 0, "200000000\n", "")
            if "docker ps" in command:
                if node.node_id == "node-30" and getattr(self, "busy_node", False):
                    return SSHResult(node.host, command, 0, "sparkrun_task_solo\n", "")
                return SSHResult(node.host, command, 0, "", "")
            if "docker build" in command:
                return SSHResult(node.host, command, 0, "build ok\n", "")
            if "docker push" in command:
                return SSHResult(node.host, command, 0, f"digest: {DIGEST}\n", "")
            if "DOCKER_CONFIG" in command:
                return getattr(self, "probe_result", None) or SSHResult(
                    node.host, command, 0, "", ""
                )
            return None

        self.transport.add_handler(handler)

    def builder(self, *, registry=None, runner=None, remote_stage_dir=cb.DEFAULT_REMOTE_STAGE):
        return ContainerImageBuilder(
            db=self.db,
            transport=self.transport,
            lease_manager=LeaseManager(self.db, self.fleet, transport=self.transport),
            receipts_root=self.root / "receipts",
            registry=registry or self.registry,
            runner=runner or self.gh,
            remote_stage_dir=remote_stage_dir,
            clock=lambda: 1_764_000_000.0,
        )

    def commands(self) -> list[str]:
        return [call.command for call in self.transport.calls]


class BuildCommandTests(unittest.TestCase):
    def test_build_command_is_the_documented_arm64_line(self) -> None:
        spec = BuildSpec.from_requirement(_requirement(build_args={"BUILD_SHA": "abc"}))
        command = docker_build_command(spec)
        self.assertIn("docker build", command)
        self.assertIn("--platform linux/arm64", command)
        self.assertIn("--build-arg BUILD_SHA=abc", command)
        self.assertIn(f"-f {DOCKERFILE}", command)
        self.assertIn(f"-t {GHCR_HOST}/littlecedar/{PACKAGE}:{TAG}", command)
        self.assertTrue(command.endswith(" ."))

    def test_spec_names_the_pushed_reference(self) -> None:
        spec = BuildSpec.from_requirement(_requirement())
        self.assertEqual(spec.base, f"{GHCR_HOST}/littlecedar/{PACKAGE}")
        self.assertEqual(spec.ref, f"{GHCR_HOST}/littlecedar/{PACKAGE}:{TAG}")

    def test_spec_normalizes_full_image_ref_package(self) -> None:
        spec = BuildSpec.from_requirement(
            _requirement(package="ghcr.io/littlecedar/littlecedar-llamacpp")
        )
        self.assertEqual(spec.package, "littlecedar-llamacpp")
        self.assertEqual(spec.base, f"{GHCR_HOST}/littlecedar/littlecedar-llamacpp")
        for bad in ("not a package!", "ghcr.io/littlecedar/nested/pkg"):
            with self.assertRaises(ContainerBuildError) as raised:
                BuildSpec.from_requirement(_requirement(package=bad))
            self.assertIn("invalid container package name", str(raised.exception))

    def test_unexecutable_requirement_names_the_missing_keys(self) -> None:
        with self.assertRaises(ContainerBuildError) as raised:
            BuildSpec.from_requirement({"kind": "build", "summary": "build it"})
        message = str(raised.exception)
        for key in ("package", "dockerfile", "tag"):
            self.assertIn(key, message)

    def test_recipe_pin_replaces_exactly_one_container_line(self) -> None:
        spec = BuildSpec.from_requirement(_requirement())
        text = f"container: ghcr.io/littlecedar/{PACKAGE}:{TAG}@{OLD_DIGEST}\ncontainer: x\n"
        with self.assertRaises(ContainerBuildError):
            pin_image_reference(text, spec, DIGEST)
        updated, replacement = pin_image_reference(
            f"container: ghcr.io/littlecedar/{PACKAGE}:{TAG}@{OLD_DIGEST}\n", spec, DIGEST
        )
        self.assertEqual(updated, f"container: {GHCR_HOST}/littlecedar/{PACKAGE}:{TAG}@{DIGEST}\n")
        self.assertEqual(replacement, f"{GHCR_HOST}/littlecedar/{PACKAGE}:{TAG}@{DIGEST}")

    def test_image_reference_parser_rejects_non_registry_text(self) -> None:
        self.assertIsNone(parse_image_ref("lmsysorg/sglang:dev@sha256:" + "a" * 64))
        ref = parse_image_ref(f"ghcr.io/littlecedar/{PACKAGE}:{TAG}@{OLD_DIGEST}")
        self.assertIsNotNone(ref)
        assert ref is not None
        self.assertEqual(ref.package, PACKAGE)
        self.assertEqual(ref.digest, OLD_DIGEST)


class RegistryClientTests(unittest.TestCase):
    def _client(self, routes):
        seen: list[tuple[str, str]] = []

        def http(url, headers, method):
            seen.append((url, method))
            for fragment, response in routes.items():
                if fragment in url:
                    return response
            raise AssertionError(f"unexpected URL {url}")

        return RegistryClient(http=http), seen

    def test_tags_list_and_manifest_heads_read_anonymously(self) -> None:
        routes = {
            "/token?": HttpResponse(200, {}, json.dumps({"token": "anon"}).encode()),
            "/tags/list": HttpResponse(200, {}, json.dumps({"tags": [TAG]}).encode()),
            f"/manifests/{TAG}": HttpResponse(200, {"Docker-Content-Digest": DIGEST}, b""),
        }
        client, seen = self._client(routes)
        tags, reason = client.tags("littlecedar", PACKAGE)
        self.assertEqual(tags, {TAG: DIGEST})
        self.assertEqual(reason, "")
        self.assertTrue(any("token" in url for url, _ in seen))

    def test_private_package_token_refusal_is_not_public(self) -> None:
        client, _ = self._client({"/token?": HttpResponse(403, {}, b"denied")})
        public, why = client.public(
            ImageRef(registry=GHCR_HOST, org="littlecedar", package=PACKAGE, tag=TAG)
        )
        self.assertFalse(public)
        self.assertIn("403", why)

    def test_lowercase_digest_header_is_read(self) -> None:
        # GHCR answers with a lower-case header name; a case-sensitive read is a
        # silent "tag absent" that would rebuild an image the registry already holds.
        routes = {
            "/token?": HttpResponse(200, {}, json.dumps({"token": "anon"}).encode()),
            "/tags/list": HttpResponse(200, {}, json.dumps({"tags": [TAG]}).encode()),
            f"/manifests/{TAG}": HttpResponse(200, {"docker-content-digest": DIGEST}, b""),
        }
        client, _ = self._client(routes)
        tags, _reason = client.tags("littlecedar", PACKAGE)
        self.assertEqual(tags, {TAG: DIGEST})

    def test_pinned_digest_must_match_the_tag(self) -> None:
        routes = {
            "/token?": HttpResponse(200, {}, json.dumps({"token": "anon"}).encode()),
            f"/manifests/{TAG}": HttpResponse(200, {"Docker-Content-Digest": DIGEST}, b""),
        }
        client, _ = self._client(routes)
        public, why = client.public(
            ImageRef(
                registry=GHCR_HOST,
                org="littlecedar",
                package=PACKAGE,
                tag=TAG,
                digest=OLD_DIGEST,
            )
        )
        self.assertFalse(public)
        self.assertIn("recipe pins", why)


class DiscoveryTests(unittest.TestCase):
    def test_known_package_listing_falls_back_to_the_repo_when_scope_is_missing(self) -> None:
        def runner(argv, timeout=60.0):
            return type(
                "Result",
                (),
                {
                    "returncode": 1,
                    "stdout": "",
                    "stderr": "gh: You need at least read:packages scope to list packages. (HTTP 403)",
                },
            )()

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "recipes/explore").mkdir(parents=True)
            (repo / RECIPE).write_text(
                f"container: ghcr.io/littlecedar/{PACKAGE}:{TAG}@{OLD_DIGEST}\n", encoding="utf-8"
            )
            discovery = discover_registry(
                repo, "littlecedar", FakeRegistry({TAG: DIGEST}), runner=runner
            )
            self.assertIn(PACKAGE, packages_referenced_in_tree(repo, "littlecedar"))
        self.assertIn("read:packages", discovery.note)
        self.assertIn(PACKAGE, discovery.packages)
        self.assertEqual(discovery.packages[PACKAGE][TAG], DIGEST)


class BuildTests(BuilderHarness):
    def test_build_captures_digest_pins_recipe_and_records_receipt(self) -> None:
        workspace = FakeWorkspace(self.source)
        spec = BuildSpec.from_requirement(_requirement())
        outcome = self.builder().build(
            self.item, spec, source_dir=self.source, workspace=workspace
        )
        self.assertFalse(outcome.reused)
        self.assertEqual(outcome.digest, DIGEST)
        self.assertIn("node-", outcome.node_id)
        build_calls = [c for c in self.commands() if "docker build" in c]
        self.assertEqual(len(build_calls), 1)
        self.assertIn('cd "$HOME"/', build_calls[0])
        self.assertNotIn("cd '~", build_calls[0])
        self.assertIn("--platform linux/arm64", build_calls[0])
        self.assertIn(f"-t ghcr.io/littlecedar/{PACKAGE}:{TAG}", build_calls[0])
        recipe = (self.source / RECIPE).read_text(encoding="utf-8")
        self.assertIn(f"@{DIGEST}", recipe)
        self.assertEqual(workspace.commits[0][0], [RECIPE])
        self.assertTrue(workspace.commits[0][1].startswith(f"Pin {PACKAGE}:"),
                        workspace.commits[0][1])
        receipt = self.db.get_receipt(outcome.receipt_id)
        assert receipt is not None
        self.assertEqual(receipt.image_digest, DIGEST)
        self.assertEqual(receipt.boot_verdict, "built")
        self.assertIn(outcome.log_path, receipt.serve_logs)
        self.assertTrue(Path(outcome.log_path).is_file())
        leases = self.db.list_leases()
        self.assertTrue(leases)
        self.assertEqual(leases[-1].purpose, LeasePurpose.BUILD)
        self.assertNotEqual(leases[-1].released_at, "")
        item = self.db.get_item(self.item.id)
        assert item is not None
        entry = item.spec["assets"]["container_builds"][-1]
        self.assertEqual(entry["digest"], DIGEST)
        # The asset records what the build consumed, not a post-build commit.
        import hashlib as _hashlib

        expected_sha = _hashlib.sha256((self.source / DOCKERFILE).read_bytes()).hexdigest()
        self.assertEqual(entry["dockerfile"]["path"], DOCKERFILE)
        self.assertEqual(entry["dockerfile"]["sha256"], expected_sha)
        self.assertEqual(entry["build_args"], {})
        self.assertEqual(entry["context"], ".")
        self.assertEqual(entry["receipt_id"], outcome.receipt_id)
        self.assertIn(entry["node"], ("node-30", "node-31", "node-32", "node-33", "node-34", "node-35"))
        self.assertNotIn("commit", entry)
        # This fixture is not a git repository, so no pin commit may be claimed.
        self.assertEqual(entry["pin_commit"], "")
        self.assertEqual(outcome.pin_commit, "")
        patches = [argv for argv in self.gh.calls if "PATCH" in argv]
        self.assertEqual(len(patches), 1)
        self.assertIn("visibility=public", patches[0])

    def test_pin_commit_is_recorded_only_when_it_is_a_real_ancestor(self) -> None:
        import subprocess

        repo = self.root / "git-source"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        for path, text in (
            (DOCKERFILE, "FROM scratch\n"),
            (RECIPE, f"container: ghcr.io/littlecedar/{PACKAGE}:{TAG}@sha256:" + "c" * 64 + "\n"),
        ):
            target = repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "base"],
            check=True,
        )
        head = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()

        class CommitWorkspace(FakeWorkspace):
            def commit_and_push(self, *, paths, message):
                self.commits.append((list(paths), message))
                return head

        spec = BuildSpec.from_requirement(_requirement())
        outcome = self.builder().build(
            self.item, spec, source_dir=repo, workspace=CommitWorkspace(repo)
        )
        entry = self.db.get_item(self.item.id).spec["assets"]["container_builds"][-1]
        self.assertEqual(entry["pin_commit"], head)
        self.assertEqual(outcome.pin_commit, head)

    def test_a_fabricated_pin_commit_is_never_recorded(self) -> None:
        class LyingWorkspace(FakeWorkspace):
            def commit_and_push(self, *, paths, message):
                self.commits.append((list(paths), message))
                return "f" * 40

        spec = BuildSpec.from_requirement(_requirement())
        outcome = self.builder().build(
            self.item, spec, source_dir=self.source, workspace=LyingWorkspace(self.source)
        )
        item = self.db.get_item(self.item.id)
        entry = item.spec["assets"]["container_builds"][-1]
        self.assertEqual(entry["pin_commit"], "")
        self.assertEqual(outcome.pin_commit, "")
        events = [
            e.event_type
            for e in self.db.list_recent_events(entity_type="item", entity_id=self.item.id)
        ]
        self.assertIn("build.pin_commit_rejected", events)

    def test_build_never_runs_on_a_node_holding_a_container(self) -> None:
        self.busy_node = True
        spec = BuildSpec.from_requirement(_requirement())
        outcome = self.builder().build(
            self.item, spec, source_dir=self.source, workspace=FakeWorkspace(self.source)
        )
        self.assertNotEqual(outcome.node_id, "node-30")
        self.assertTrue(
            all("docker build" not in c or "node-30" not in c for c in self.commands())
        )
        build_calls = [
            call for call in self.transport.calls if "docker build" in call.command
        ]
        self.assertEqual(build_calls[0].node_id, "node-31")

    def test_build_refuses_when_no_node_is_free(self) -> None:
        self.db.create_lease(
            holder="peer",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=tuple(node.node_id for node in self.fleet.nodes),
            expires_at=time.time() + 3600.0,
        )
        spec = BuildSpec.from_requirement(_requirement())
        with self.assertRaises(ContainerBuildError) as raised:
            self.builder().build(self.item, spec, source_dir=self.source)
        self.assertIn("no free GB10 node", str(raised.exception))
        self.assertFalse(any("docker build" in c for c in self.commands()))

    def test_known_package_is_reused_without_a_build(self) -> None:
        self.registry.tags_by_package[PACKAGE] = {TAG: DIGEST}
        self.registry.public_now = True
        spec = BuildSpec.from_requirement(_requirement())
        workspace = FakeWorkspace(self.source)
        outcome = self.builder().build(
            self.item, spec, source_dir=self.source, workspace=workspace
        )
        self.assertTrue(outcome.reused)
        self.assertEqual(outcome.digest, DIGEST)
        self.assertFalse(any("docker build" in c for c in self.commands()))
        self.assertEqual(self.db.list_leases(), [])
        self.assertIn(f"@{DIGEST}", (self.source / RECIPE).read_text(encoding="utf-8"))

    def test_known_package_reuse_requires_the_recipe_to_name_it(self) -> None:
        self.registry.tags_by_package[PACKAGE] = {"other-tag": DIGEST}
        self.registry.public_now = True
        spec = BuildSpec.from_requirement(_requirement())
        outcome = self.builder().build(self.item, spec, source_dir=self.source)
        self.assertFalse(outcome.reused)
        self.assertTrue(any("docker build" in c for c in self.commands()))

    def test_visibility_refusal_is_an_actionable_missing_scope(self) -> None:
        denied = FakeRunner(
            returncode=1,
            stderr="gh: Not Found (HTTP 404) - package settings are not readable",
        )
        spec = BuildSpec.from_requirement(_requirement())
        with self.assertRaises(ContainerBuildError) as raised:
            self.builder(runner=denied).build(self.item, spec, source_dir=self.source)
        message = str(raised.exception)
        self.assertIn("write:packages", message)
        self.assertIn("read:packages", message)
        self.assertIn("not anonymously pullable", message)

    def test_visibility_refusal_is_not_fatal_when_the_package_is_already_public(self) -> None:
        denied = FakeRunner(returncode=1, stderr="gh: Forbidden (HTTP 403)")
        self.registry.public_now = True
        spec = BuildSpec.from_requirement(_requirement())
        outcome = self.builder(runner=denied).build(self.item, spec, source_dir=self.source)
        self.assertEqual(outcome.digest, DIGEST)
        self.assertFalse([argv for argv in denied.calls if "PATCH" in argv])

    def test_anonymous_pull_probe_failure_fails_closed(self) -> None:
        self.registry.public_now = True
        self.probe_result = SSHResult("198.51.100.31", "probe", 1, "", "unauthorized\n")
        spec = BuildSpec.from_requirement(_requirement())
        with self.assertRaises(ContainerBuildError) as raised:
            self.builder().build(self.item, spec, source_dir=self.source)
        self.assertIn("anonymous pull probe failed", str(raised.exception))
        self.assertIn("unauthorized", str(raised.exception))

    def test_disk_preflight_refuses_a_small_node(self) -> None:
        self.transport.handlers.insert(
            0,
            lambda node, command, stdin: (
                SSHResult(node.host, command, 0, "1024\n", "")
                if "df -Pk" in command
                else None
            ),
        )
        spec = BuildSpec.from_requirement(_requirement())
        with self.assertRaises(ContainerBuildError) as raised:
            self.builder().build(self.item, spec, source_dir=self.source)
        self.assertIn("GiB free", str(raised.exception))
        self.assertFalse(any("docker build" in c for c in self.commands()))

    def test_remote_dir_is_one_quoted_absolute_path(self) -> None:
        # Every remote command derives its cd/rm target from remote_shell_path:
        # `~/` becomes "$HOME"/, spaces stay one word, an absolute path stays quoted.
        from autofactory.ssh import remote_shell_path

        stamp = "20251124T160000Z"
        item_id = self.item.id
        cases = {
            "~/.local/share/autofactory-stage": (
                f'cd "$HOME"/.local/share/autofactory-stage/builds/{item_id}-{stamp} && '
                "docker build"
            ),
            "~/my stage": (
                f'cd "$HOME"/\'my stage/builds/{item_id}-{stamp}\' && docker build'
            ),
            "/srv/auto factory": (
                f'cd \'/srv/auto factory/builds/{item_id}-{stamp}\' && docker build'
            ),
        }
        for stage, expected in cases.items():
            with self.subTest(stage=stage):
                spec = BuildSpec.from_requirement(_requirement())
                self.builder(remote_stage_dir=stage).build(
                    self.item, spec, source_dir=self.source
                )
                build_calls = [c for c in self.commands() if "docker build" in c]
                self.assertTrue(build_calls[-1].startswith(expected), build_calls[-1][:160])
                remote_dir = f"{stage.rstrip('/')}/builds/{item_id}-{stamp}"
                if stage.startswith("~/"):
                    # Mutation control: replacing the helper with naive quoting
                    # single-quotes the tilde and the exact assertion above fails.
                    self.assertNotEqual(shlex.quote(remote_dir), remote_shell_path(remote_dir))
                    self.assertFalse(
                        build_calls[-1].startswith(f"cd {shlex.quote(remote_dir)}")
                    )
                cleanup = [c for c in self.commands() if "rm -rf" in c]
                self.assertTrue(cleanup[-1].startswith(f"rm -rf {remote_shell_path(remote_dir)}"))

    def test_unsafe_remote_stage_dir_fails_at_construction(self) -> None:
        from autofactory.ssh import SSHError

        with self.assertRaises(SSHError):
            self.builder(remote_stage_dir="relative/stage")

    def test_missing_dockerfile_is_refused_before_any_lease(self) -> None:
        spec = BuildSpec.from_requirement(_requirement(dockerfile="recipes/explore/Dockerfile.absent"))
        with self.assertRaises(ContainerBuildError):
            self.builder().build(self.item, spec, source_dir=self.source)
        self.assertEqual(self.db.list_leases(), [])


class SupportBuildGateTests(BuilderHarness):
    """The support path executes an approved build gate once, from its own branch."""

    def _support_item(self):
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Delegated sm_121 image",
            track="support",
            stage=Stage.AUTHORING,
            status=ItemStatus.QUEUED,
            recipe_path=RECIPE,
            spec={"support": {"workspace_path": str(self.source)}},
        )
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "build the image",
            details={
                "boundary": "spend",
                "decision_kind": "spend",
                "requirements": [_requirement()],
                "question": "build?",
            },
            pause_item=False,
        )
        self.db.resolve_gate(gate.id, GateStatus.APPROVED, actor="operator")
        return self.db.get_item(item.id), gate

    def test_only_approved_build_gates_run_once(self) -> None:
        from autofactory.pipeline.support import _build_requirement_pairs, _materialize_approved_builds

        item, gate = self._support_item()
        self.assertEqual(_build_requirement_pairs(self.db, item), [(gate.id, [_requirement()])])

        calls: list[tuple[str, Any]] = []

        def asset_build(item_arg, requirement, workspace):
            calls.append((requirement["package"], workspace))
            return {"package": requirement["package"], "digest": DIGEST, "tag": TAG}

        workspace = FakeWorkspace(self.source)
        updated, failure = _materialize_approved_builds(
            self.db, item, asset_build=asset_build, workspace=workspace, actor="support"
        )
        self.assertIsNone(failure)
        self.assertEqual(len(calls), 1)
        self.assertEqual(updated.spec["support"]["container_builds"][gate.id][0]["digest"], DIGEST)
        # A second pass never rebuilds the same approved gate.
        again, failure = _materialize_approved_builds(
            self.db, updated, asset_build=asset_build, workspace=workspace, actor="support"
        )
        self.assertIsNone(failure)
        self.assertEqual(len(calls), 1)
        self.assertEqual(_build_requirement_pairs(self.db, again), [])

    def test_a_build_asset_recorded_mid_build_does_not_drop_the_gate(self) -> None:
        from autofactory.pipeline.support import (
            _build_requirement_pairs,
            _materialize_approved_builds,
        )

        item, gate = self._support_item()

        def asset_build(item_arg, requirement, workspace):
            # The real executor records the built asset on the item mid-build.
            current = self.db.get_item(item_arg.id)
            assert current is not None
            spec = dict(current.spec)
            assets = dict(spec.get("assets") or {})
            assets["container_builds"] = [{"package": PACKAGE, "digest": DIGEST}]
            spec["assets"] = assets
            self.db.update_item(
                current.id, expected_version=current.version, spec=spec, actor="build"
            )
            return {"package": requirement["package"], "digest": DIGEST, "tag": TAG}

        updated, failure = _materialize_approved_builds(
            self.db,
            item,
            asset_build=asset_build,
            workspace=FakeWorkspace(self.source),
            actor="support",
        )
        self.assertIsNone(failure)
        self.assertEqual(updated.spec["support"]["container_builds"][gate.id][0]["digest"], DIGEST)
        self.assertEqual(updated.spec["assets"]["container_builds"][-1]["digest"], DIGEST)
        self.assertEqual(_build_requirement_pairs(self.db, updated), [])

    def _recorded_asset_build(self, **overrides):
        entry = {
            "package": PACKAGE,
            "image": f"{GHCR_HOST}/littlecedar/{PACKAGE}",
            "tag": TAG,
            "digest": DIGEST,
            "dockerfile": {"path": DOCKERFILE},
            "build_args": {},
            "platform": cb.BUILD_PLATFORM,
            "context": ".",
        }
        entry.update(overrides)
        return entry

    def test_a_recorded_asset_build_reconciles_a_lost_support_ledger(self) -> None:
        from autofactory.pipeline.support import (
            _build_requirement_pairs,
            _materialize_approved_builds,
        )

        def acquisition(builds):
            return {
                "support": {
                    "asset_acquisitions": [
                        {"id": "asset-item-1", "requirements": [_requirement()]}
                    ]
                },
                "assets": {"container_builds": builds},
            }

        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Verifying with a lost build receipt",
            track="support",
            stage=Stage.VERIFYING,
            status=ItemStatus.QUEUED,
            recipe_path=RECIPE,
            spec=acquisition([self._recorded_asset_build()]),
        )
        updated, failure = _materialize_approved_builds(
            self.db, item, asset_build=None, workspace=None, actor="support"
        )
        self.assertIsNone(failure)
        self.assertEqual(
            updated.spec["support"]["container_builds"]["asset-item-1"][0]["digest"],
            DIGEST,
        )
        self.assertEqual(_build_requirement_pairs(self.db, updated), [])

        mismatch = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Recorded build names another tag",
            track="support",
            stage=Stage.VERIFYING,
            status=ItemStatus.QUEUED,
            recipe_path=RECIPE,
            spec=acquisition([self._recorded_asset_build(tag="other-tag")]),
        )
        _updated, failure = _materialize_approved_builds(
            self.db,
            mismatch,
            asset_build=lambda *_: {},
            workspace=None,
            actor="support",
        )
        self.assertIsNotNone(failure)
        self.assertIn("authoring workspace", failure.detail)

    def test_authoring_rebuild_still_runs_with_a_recorded_receipt(self) -> None:
        from autofactory.pipeline.support import _materialize_approved_builds

        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Authoring rebuild of the same tag",
            track="support",
            stage=Stage.AUTHORING,
            status=ItemStatus.QUEUED,
            recipe_path=RECIPE,
            spec={
                "support": {
                    "asset_acquisitions": [
                        {"id": "asset-item-2", "requirements": [_requirement()]}
                    ]
                },
                "assets": {"container_builds": [self._recorded_asset_build()]},
            },
        )
        calls: list[str] = []

        def asset_build(item_arg, requirement, workspace):
            calls.append(requirement["tag"])
            return {"package": PACKAGE, "digest": OLD_DIGEST, "tag": TAG}

        updated, failure = _materialize_approved_builds(
            self.db,
            item,
            asset_build=asset_build,
            workspace=FakeWorkspace(self.source),
            actor="support",
        )
        self.assertIsNone(failure)
        self.assertEqual(calls, [TAG])
        self.assertEqual(
            updated.spec["support"]["container_builds"]["asset-item-2"][0]["digest"],
            OLD_DIGEST,
        )

    def test_unapproved_build_gate_does_not_run(self) -> None:
        from autofactory.pipeline.support import _build_requirement_pairs

        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Pending build",
            track="support",
            stage=Stage.AUTHORING,
            status=ItemStatus.QUEUED,
            spec={"support": {}},
        )
        self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "build the image",
            details={"requirements": [_requirement()], "question": "build?"},
            pause_item=False,
        )
        self.assertEqual(_build_requirement_pairs(self.db, self.db.get_item(item.id)), [])

    def test_a_prose_only_build_requirement_never_blocks_a_turn(self) -> None:
        from autofactory.pipeline.support import (
            _build_requirement_pairs,
            _materialize_approved_builds,
        )

        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Manual build instruction",
            track="support",
            stage=Stage.VERIFYING,
            status=ItemStatus.QUEUED,
            spec={"support": {}},
        )
        # The requirement only carries the operator's docker line, so the builder
        # would reject it on every turn; the image itself was built by hand.
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "build the image",
            details={
                "requirements": [
                    {
                        "kind": "build",
                        "summary": "From a checkout, run docker build -f Dockerfile.x .",
                    }
                ],
                "question": "build?",
            },
            pause_item=False,
        )
        self.db.resolve_gate(gate.id, GateStatus.APPROVED, actor="operator")
        item = self.db.get_item(item.id)
        self.assertEqual(_build_requirement_pairs(self.db, item), [])

        def explode(item_arg, requirement, workspace):  # pragma: no cover - the guard
            raise AssertionError("a prose requirement must not reach the builder")

        _updated, failure = _materialize_approved_builds(
            self.db, item, asset_build=explode, workspace=FakeWorkspace(self.source), actor="support"
        )
        self.assertIsNone(failure)

    def test_a_failed_build_returns_a_failed_stage_result(self) -> None:
        from autofactory.pipeline.support import _materialize_approved_builds

        item, _gate = self._support_item()

        def deny(item_arg, requirement, workspace):
            raise ContainerBuildError("docker build failed", detail="rc=137")

        _item, failure = _materialize_approved_builds(
            self.db, item, asset_build=deny, workspace=FakeWorkspace(self.source), actor="support"
        )
        assert failure is not None
        self.assertFalse(failure.ok)
        self.assertEqual(failure.error_class, "AssetAcquisitionError")
        self.assertIn("rc=137", failure.detail)


class AssetAcquirerTests(BuilderHarness):
    """The production acquirer executes structured build requirements instead of refusing."""

    def _acquirer(self, builder, checkout):
        from autofactory.config import OmpConfig, OmpStageBudget, SchedulerConfig
        from autofactory.runtime import make_head_asset_acquirer
        from types import SimpleNamespace

        paths = SimpleNamespace(
            repo_dir=self.root / "repo",
            state_dir=self.root / "state",
            workspaces_dir=self.root / "state" / "workspaces",
            receipts_dir=self.root / "state" / "receipts",
        )
        cfg = SimpleNamespace(
            app=SimpleNamespace(
                paths=paths,
                omp=OmpConfig(binary="omp", default_model="@task", stages={}),
                scheduler=SchedulerConfig(),
                sparkrun=SimpleNamespace(binary="sparkrun", home_override=None),
                github=SimpleNamespace(gh_binary="gh"),
            ),
            fleet=self.fleet,
        )
        return make_head_asset_acquirer(
            cfg,
            self.transport,
            db=self.db,
            lease_manager=LeaseManager(self.db, self.fleet, transport=self.transport),
            builder=builder,
            checkout=checkout,
        )

    def test_acquirer_builds_every_requirement_on_the_item_checkout(self) -> None:
        from autofactory.pipeline.preprod import AssetCheckResult

        class RecordingBuilder:
            def __init__(self):
                self.calls = []

            def build(self, item, spec, *, source_dir, workspace, actor):
                self.calls.append((spec.package, source_dir, actor))
                from autofactory.containerbuild import ContainerBuildOutcome

                return ContainerBuildOutcome(
                    spec=spec, digest=DIGEST, node_id="node-31", log_path="/tmp/build.log"
                )

        builder = RecordingBuilder()
        workspace = FakeWorkspace(self.source)
        acquirer = self._acquirer(builder, lambda item: workspace)
        info = AssetCheckResult(
            needs_download=False,
            needs_container_build=True,
            details={"build": _requirement()},
        )
        acquirer(self.item, info)
        self.assertEqual(builder.calls, [(PACKAGE, self.source, "asset-acquirer")])
        self.assertTrue(workspace.cleaned)
        events = self.db.list_recent_events(entity_type="item", entity_id=self.item.id)
        self.assertIn("asset.container_build", [event.event_type for event in events])

    def test_acquirer_refuses_a_build_without_a_structured_requirement(self) -> None:
        from autofactory.pipeline.preprod import AssetCheckResult
        from autofactory.runtime import build_requirements

        info = AssetCheckResult(needs_download=False, needs_container_build=True)
        with self.assertRaises(ContainerBuildError) as raised:
            build_requirements(info, self.item)
        self.assertIn("container_build", str(raised.exception))

    def test_build_requirements_read_fit_and_ignore_downloads(self) -> None:
        from autofactory.pipeline.preprod import AssetCheckResult
        from autofactory.runtime import build_requirements

        fit_item = type(
            "Item", (), {"fit": {"container_build": _requirement()}}
        )()
        self.assertEqual(
            build_requirements(
                AssetCheckResult(needs_download=False, needs_container_build=True), fit_item
            ),
            [_requirement()],
        )
        mixed = AssetCheckResult(
            needs_download=True,
            needs_container_build=True,
            details={
                "requirements": [
                    {"kind": "download", "summary": "weights"},
                    _requirement(),
                ]
            },
        )
        self.assertEqual(build_requirements(mixed, self.item), [_requirement()])


if __name__ == "__main__":
    unittest.main()
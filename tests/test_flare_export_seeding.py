"""Behavioral checks for the Flare export script and its credential transfers."""

from __future__ import annotations

import hashlib
import os
import shlex
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
EXPORT_SCRIPT = REPO_ROOT / "recipes" / "ds4" / "export-flare-dsv41-weightless-core.sh"
PUBLISH_SCRIPT = REPO_ROOT / "recipes" / "ds4" / "publish-flare-dsv41-weightless-hf.sh"
SOURCE = EXPORT_SCRIPT.read_text()
PUBLISH_SOURCE = PUBLISH_SCRIPT.read_text()


def _function_source(name: str) -> str:
    start = SOURCE.index(f"{name}() {{")
    end = SOURCE.index("\n}", start) + len("\n}")
    return SOURCE[start:end]


def _remote_source(anchor: str) -> str:
    start = SOURCE.index(anchor) + len(anchor)
    end = SOURCE.index("\nREMOTE", start)
    return SOURCE[start:end]


RUNNER = _function_source("run_host_script_with_stdin")
PLAIN_RUNNER = _function_source("run_host_script")
SEED_SCRIPT = _remote_source(
    "run_host_script_with_stdin \"${host}\" \"${wroot}\" 3<<'REMOTE'\n"
)
TRUST_SCRIPT = _remote_source(
    "\"${HOSTS[$i]}\" \"${HOST_WORK_ROOTS[$i]}\" 3<<'REMOTE'\n"
)
POST_EXPORT_VERIFY_SCRIPT = _remote_source(
    "\"${HOST_WORK_ROOTS[0]}\" \"${EXPORT_CONTAINER_ENTRY}\" \"${WORLD}\" <<'REMOTE'\n"
)
POST_STAGE_VERIFY_SCRIPT = _remote_source(
    "\"${DOCKER_BIN}\" \"${PREPARE_IMAGE}\" \"${sdir}\" \"${i}\" \"${WORLD}\" <<'REMOTE'\n"
)
_publish_start = PUBLISH_SOURCE.index('pub_real="$(cd "${PUBLISH_DIR}" && pwd)"')
_publish_end = PUBLISH_SOURCE.index("\n#####################################################################\n# 4.", _publish_start)
PUBLISH_VERIFY_SCRIPT = PUBLISH_SOURCE[_publish_start:_publish_end]
_stage_core_start = SOURCE.index('  if is_local_host "${HOSTS[0]}"; then\n    tar -C "${EXPORT_HOST_DIR}"')
_stage_trust_start = SOURCE.index('  run_host_script_with_stdin "${peer}" "${peer_stage}" "${peer_trust}"', _stage_core_start)
STAGING_CORE_SCRIPT = SOURCE[_stage_core_start:_stage_trust_start].rstrip() + "\n"
_stage_trust_end = SOURCE.index("\nREMOTE", _stage_trust_start) + len("\nREMOTE")
STAGING_TRUST_SCRIPT = SOURCE[_stage_trust_start:_stage_trust_end] + "\n"
_publish_helpers_start = PUBLISH_SOURCE.index("  is_local_host() {")
_publish_helpers_end = PUBLISH_SOURCE.index("  IFS=',' read -r -a SH_LIST", _publish_helpers_start)
PUBLISH_STAGE_HELPERS = PUBLISH_SOURCE[_publish_helpers_start:_publish_helpers_end]
_publish_transfer_start = PUBLISH_SOURCE.index('    if is_local_host "${h}"; then\n      cp -al "${pub_real}/."')
_publish_transfer_end = PUBLISH_SOURCE.index("\n    fi\n", _publish_transfer_start) + len("\n    fi\n")
PUBLISH_STAGE_TRANSFER = PUBLISH_SOURCE[_publish_transfer_start:_publish_transfer_end]


class ExportRoceSpinLimit(unittest.TestCase):
    HOSTS = "spark-a.example,spark-b.example,spark-c.example,spark-d.example"

    def _dry_run(self, *extra_args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "bash",
                str(EXPORT_SCRIPT),
                "--hosts",
                self.HOSTS,
                "--rendezvous-ip",
                "192.0.2.1",
                "--hf-home",
                "/cache/huggingface",
                "--dry-run",
                *extra_args,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    @staticmethod
    def _rank0_args(stdout: str) -> list[str]:
        line = next(
            line for line in stdout.splitlines() if line.strip().startswith("rank 0 cmd:")
        )
        return shlex.split(line.split("rank 0 cmd:", 1)[1])

    def test_default_sparkarena_forwards_explicit_20000000(self) -> None:
        default = self._dry_run()
        explicit = self._dry_run("--roce-spin-limit", "20000000")
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assertEqual(explicit.returncode, 0, explicit.stderr)
        args = self._rank0_args(default.stdout)
        self.assertEqual(args[args.index("--roce-spin-limit") + 1], "20000000")
        self.assertIn("  roce_spin:     20000000\n", default.stdout)
        self.assertEqual(
            self._rank0_args(default.stdout),
            self._rank0_args(explicit.stdout),
        )

    def test_custom_spin_limit_reaches_rank0_export(self) -> None:
        proc = self._dry_run("--roce-spin-limit", "123456")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        args = self._rank0_args(proc.stdout)
        self.assertEqual(args[args.index("--roce-spin-limit") + 1], "123456")
        self.assertIn("  roce_spin:     123456\n", proc.stdout)

    def test_invalid_spin_limits_are_rejected(self) -> None:
        for value in ("0", "-1", "abc", "4294967296"):
            with self.subTest(value=value):
                proc = self._dry_run("--roce-spin-limit", value)
                self.assertEqual(proc.returncode, 2)
                self.assertIn("--roce-spin-limit", proc.stderr)

    def test_extra_ignition_args_cannot_override_spin_limit(self) -> None:
        for extra in ("--roce-spin-limit 5", "--roce-spin-limit=5"):
            with self.subTest(extra=extra):
                proc = self._dry_run("--extra-ignition-args", extra)
                self.assertEqual(proc.returncode, 2)
                self.assertIn("--extra-ignition-args must not set --roce-spin-limit", proc.stderr)


class ExportSeeding(unittest.TestCase):
    def _run_remote(
        self,
        remote_script: str,
        data: bytes,
        work_root: Path,
        *,
        transport: str = "local",
        command_log: Path | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        if transport == "local":
            is_local = 'is_local_host() { [[ "$1" == "local-rank" ]]; }\n'
            ssh_setup = "SSH_CMD=(ssh)\n"
            host = "local-rank"
        else:
            self.assertIsNotNone(command_log)
            is_local = 'is_local_host() { return 1; }\n'
            ssh_setup = f"SSH_CMD=({shlex.quote(str(self.fake_ssh))})\n"
            host = "remote-rank"
        shell = (
            "set -euo pipefail\n"
            + is_local
            + 'ssh_target() { printf \'%s\' "$1"; }\n'
            + ssh_setup
            + RUNNER
            + f"\ncat | run_host_script_with_stdin {shlex.quote(host)} "
            + f"{shlex.quote(str(work_root))} 3<<'REMOTE'\n"
            + remote_script
            + "\nREMOTE\n"
        )
        env = os.environ.copy()
        if command_log is not None:
            env["SSH_COMMAND_LOG"] = str(command_log)
        return subprocess.run(
            ["bash", "-c", shell],
            input=data,
            capture_output=True,
            env=env,
            check=False,
        )

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "rank work root"
        (self.root / "private").mkdir(parents=True)
        self.fake_ssh = Path(self.temp.name) / "fake-ssh"
        self.fake_ssh.write_text(
            "#!/bin/sh\n"
            'printf \'%s\\n\' "$2" >> "$SSH_COMMAND_LOG"\n'
            'exec /bin/bash -c "$2"\n'
        )
        self.fake_ssh.chmod(0o755)

    def _assert_private_files(self, expected_hf_env: bytes) -> None:
        private = self.root / "private"
        self.assertEqual((private / "agent.token").read_bytes(), b"agent-secret")
        self.assertEqual(
            (private / "config.toml").read_text(),
            "[paths]\n"
            'hub_cache = "/cache/huggingface/hub"\n'
            'kernel_cache = "/work/kernels"\n'
            'core_cache = "/work/exports"\n'
            'cuda = "/usr/local/cuda"\n\n'
            "[preparation]\n"
            'checkpoint_token_file = "/work/private/agent.token"\n',
        )
        self.assertEqual((private / "hf.env").read_bytes(), expected_hf_env)
        for name in ("agent.token", "config.toml", "hf.env"):
            with self.subTest(file=name):
                self.assertEqual(stat.S_IMODE((private / name).stat().st_mode), 0o600)

    def test_seed_local_with_hf_token(self) -> None:
        proc = self._run_remote(SEED_SCRIPT, b"agent-secret\nhf-secret\n", self.root)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertEqual(proc.stdout.decode(), hashlib.sha256(b"agent-secret").hexdigest() + "\n")
        self._assert_private_files(b"HF_TOKEN=hf-secret\n")

    def test_seed_local_without_hf_token(self) -> None:
        proc = self._run_remote(SEED_SCRIPT, b"agent-secret\n\n", self.root)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self._assert_private_files(b"")

    def test_seed_over_ssh_keeps_secrets_out_of_remote_command(self) -> None:
        command_log = Path(self.temp.name) / "ssh-command"
        proc = self._run_remote(
            SEED_SCRIPT,
            b"agent-secret\nhf-secret\n",
            self.root,
            transport="ssh",
            command_log=command_log,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self._assert_private_files(b"HF_TOKEN=hf-secret\n")
        remote_command = command_log.read_text()
        self.assertNotIn("agent-secret", remote_command)
        self.assertNotIn("hf-secret", remote_command)
        self.assertIn(str(self.root).replace(" ", "\\ "), remote_command)

    def test_truncated_credential_input_writes_nothing(self) -> None:
        proc = self._run_remote(SEED_SCRIPT, b"agent-secret\n", self.root)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"missing HF token input line", proc.stderr)
        self.assertEqual(list((self.root / "private").iterdir()), [])

    def test_trust_bundle_local_and_over_ssh(self) -> None:
        payload = (
            b'{"publisher_json":"[{\\"namespace\\":\\"littlecedar\\"}]\\n",'
            b'"trust_toml":"[[trusted]]\\nfingerprint = \\"abc\\"\\n",'
            b'"fingerprint":"abc"}'
        )
        for transport in ("local", "ssh"):
            with self.subTest(transport=transport):
                trust_dir = self.root / transport / "trust"
                trust_dir.parent.mkdir(parents=True, exist_ok=True)
                command_log = Path(self.temp.name) / f"ssh-{transport}-command"
                proc = self._run_remote(
                    TRUST_SCRIPT,
                    payload,
                    trust_dir.parent,
                    transport=transport,
                    command_log=command_log if transport == "ssh" else None,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr.decode())
                self.assertEqual(
                    (trust_dir / "publisher.json").read_text(),
                    '[{"namespace":"littlecedar"}]\n',
                )
                self.assertEqual(
                    (trust_dir / "trust.toml").read_text(),
                    '[[trusted]]\nfingerprint = "abc"\n',
                )
                if transport == "ssh":
                    remote_command = command_log.read_text()
                    self.assertNotIn("littlecedar", remote_command)
                    self.assertIn(str(trust_dir.parent).replace(" ", "\\ "), remote_command)

    def test_truncated_trust_bundle_writes_nothing(self) -> None:
        trust_dir = self.root / "trust"
        proc = self._run_remote(TRUST_SCRIPT, b'{"publisher_json":', self.root)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(trust_dir.exists())

    def _inspect_docker(self) -> tuple[Path, Path, dict[str, str]]:
        arg_log = Path(self.temp.name) / "docker-args"
        fake_docker = Path(self.temp.name) / "fake-docker"
        fake_docker.write_text(
            "#!/bin/sh\n"
            'printf \'%s\\n\' "$*" >> "$DOCKER_ARG_LOG"\n'
            'case " $* " in\n'
            '  *" --core-cache /tmp/flare-inspect-cores "*) ;;\n'
            '  *) echo "Error: Permission denied (os error 13)" >&2; exit 1 ;;\n'
            'esac\n'
            'rank=0; prev=\n'
            'for arg in "$@"; do\n'
            '  [ "$prev" = "--rank" ] && rank="$arg"\n'
            '  prev="$arg"\n'
            'done\n'
            'printf \'{"core":{"cluster":{"world":4}},"ranks":[{"rank":%s}]}\\n\' "$rank"\n'
        )
        fake_docker.chmod(0o755)
        env = os.environ.copy()
        env["DOCKER_ARG_LOG"] = str(arg_log)
        return fake_docker, arg_log, env

    def _assert_non_root_inspect_calls(self, calls: list[str]) -> None:
        user = f"--user {os.getuid()}:{os.getgid()}"
        for call in calls:
            self.assertIn("--core-cache /tmp/flare-inspect-cores", call)
            self.assertIn(user, call)
            self.assertNotIn("--user 0:0", call)

    def test_verification_uses_writable_core_cache(self) -> None:
        fake_docker, arg_log, env = self._inspect_docker()
        for script, args in (
            (POST_EXPORT_VERIFY_SCRIPT, (str(fake_docker), "image", self.root, "/work/entry", "4")),
            (POST_STAGE_VERIFY_SCRIPT, (str(fake_docker), "image", self.root, "2", "4")),
        ):
            with self.subTest(script=script[:24]):
                proc = subprocess.run(
                    ["bash", "-s", "--", *args],
                    input=script.encode(),
                    capture_output=True,
                    env=env,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        calls = arg_log.read_text().splitlines()
        self.assertEqual(len(calls), 5)
        self._assert_non_root_inspect_calls(calls)

    def test_publish_verification_uses_writable_core_cache(self) -> None:
        fake_docker, arg_log, env = self._inspect_docker()
        pub_dir = self.root / "published"
        vpub_dir = self.root / "vpub"
        vtrust_dir = self.root / "vtrust"
        for directory in (pub_dir, vpub_dir, vtrust_dir):
            directory.mkdir()
        script = (
            "set -euo pipefail\n"
            "log() { :; }\n"
            f"DOCKER_BIN={shlex.quote(str(fake_docker))}\n"
            f"PUBLISH_DIR={shlex.quote(str(pub_dir))}\n"
            f"VERIFY_PUB_JSON={shlex.quote(str(vpub_dir / 'publisher.json'))}\n"
            f"VERIFY_TRUST_TOML={shlex.quote(str(vtrust_dir / 'trust.toml'))}\n"
            "PREPARE_IMAGE=image\n"
            + PUBLISH_VERIFY_SCRIPT
        )
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        calls = arg_log.read_text().splitlines()
        self.assertEqual(len(calls), 4)
        self._assert_non_root_inspect_calls(calls)

    def test_staging_streams_archive_with_fd_separated_script(self) -> None:
        source_dir = self.root / "exported-core"
        source_dir.mkdir()
        (source_dir / "payload.bin").write_bytes(b"exported payload")
        for label, source_host, peer_host in (
            ("local", "local-rank", "local-rank"),
            ("ssh", "remote-source", "remote-peer"),
        ):
            with self.subTest(transport=label):
                peer_stage = self.root / f"peer-{label}"
                staging = peer_stage / ".core.staging.run1"
                staging.mkdir(parents=True)
                env = os.environ.copy()
                env["SSH_COMMAND_LOG"] = str(Path(self.temp.name) / f"ssh-{label}.log")
                shell = (
                    "set -euo pipefail\n"
                    'is_local_host() { [[ "$1" == "local-rank" ]]; }\n'
                    'ssh_target() { printf \'%s\' "$1"; }\n'
                    + (f"SSH_CMD=({shlex.quote(str(self.fake_ssh))})\n"
                       if label == "ssh" else "SSH_CMD=(ssh)\n")
                    + PLAIN_RUNNER + "\n" + RUNNER + "\n"
                    + f"EXPORT_HOST_DIR={shlex.quote(str(source_dir))}\n"
                    + f"peer={shlex.quote(peer_host)}\n"
                    + f"peer_stage={shlex.quote(str(peer_stage))}\n"
                    + "RUN_ID=run1\n"
                    + f"HOSTS=({shlex.quote(source_host)})\n"
                    + STAGING_CORE_SCRIPT
                )
                proc = subprocess.run(
                    ["bash", "-s"], input=shell.encode(), capture_output=True, env=env, check=False
                )
                self.assertEqual(proc.returncode, 0, proc.stderr.decode())
                self.assertEqual((staging / "payload.bin").read_bytes(), b"exported payload")

    def test_publish_restage_streams_archive_with_fd_separated_script(self) -> None:
        source_dir = self.root / "published-core"
        source_dir.mkdir()
        (source_dir / "payload.bin").write_bytes(b"signed payload")
        for label, host in (("local", "localhost"), ("ssh", "remote-peer")):
            with self.subTest(transport=label):
                peer_stage = self.root / f"publish-peer-{label}"
                (peer_stage / ".core.prod.run1").mkdir(parents=True)
                env = os.environ.copy()
                env["SSH_COMMAND_LOG"] = str(Path(self.temp.name) / f"publish-ssh-{label}.log")
                shell = (
                    "set -euo pipefail\n"
                    + PUBLISH_STAGE_HELPERS
                    + f"SSH_CMD=({shlex.quote(str(self.fake_ssh))})\n"
                    + "SSH_USER=\n"
                    + f"pub_real={shlex.quote(str(source_dir))}\n"
                    + f"sdir={shlex.quote(str(peer_stage))}\n"
                    + "RUN_STAMP=run1\n"
                    + f"h={shlex.quote(host)}\n"
                    + PUBLISH_STAGE_TRANSFER
                )
                proc = subprocess.run(
                    ["bash", "-s"], input=shell.encode(), capture_output=True, env=env, check=False
                )
                self.assertEqual(proc.returncode, 0, proc.stderr.decode())
                self.assertEqual(
                    (peer_stage / ".core.prod.run1" / "payload.bin").read_bytes(),
                    b"signed payload",
                )

    def test_staging_trust_runs_through_fd_separated_helper(self) -> None:
        peer_stage = self.root / "trust-peer"
        staging = peer_stage / ".core.staging.run1"
        staging.mkdir(parents=True)
        (peer_stage / "trust").mkdir()
        (staging / "marker").write_text("core")
        trust_dir = self.root / "peer-trust"
        trust_dir.mkdir()
        (trust_dir / "publisher.json").write_text("pub")
        (trust_dir / "trust.toml").write_text("trust")
        shell = (
            "set -euo pipefail\n"
            'is_local_host() { [[ "$1" == "local-rank" ]]; }\n'
            'ssh_target() { printf \'%s\' "$1"; }\n'
            "SSH_CMD=(ssh)\n"
            + PLAIN_RUNNER + "\n" + RUNNER + "\n"
            + "peer=local-rank\n"
            + f"peer_stage={shlex.quote(str(peer_stage))}\n"
            + f"peer_trust={shlex.quote(str(trust_dir))}\n"
            + "RUN_ID=run1\n"
            + STAGING_TRUST_SCRIPT
        )
        proc = subprocess.run(["bash", "-s"], input=shell.encode(), capture_output=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertEqual((peer_stage / "core" / "marker").read_text(), "core")
        self.assertEqual((peer_stage / "trust" / "publisher.json").read_text(), "pub")
        self.assertEqual((peer_stage / "trust" / "trust.toml").read_text(), "trust")


if __name__ == "__main__":
    unittest.main()
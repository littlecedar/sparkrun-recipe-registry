"""Guards tools/upgrade-picom.sh — the fingerprint the pin is built on.

Why this file exists. The upgrade script passes one value (BUILD_SHA) to the
image build, the Dockerfile recomputes it from the build context, and the image
label carries it back; a drift between those three means a rebuilt image can be
pinned as if it were the measured one. The formula is text in two places (the
script's `sed`/`sha256sum` and the Dockerfile's recompute RUN), so this file
holds both to an independent Python computation over the same inputs, and runs
the Dockerfile's own snippet under bash so a formula edit that drifts fails
here instead of shipping.

Nothing here touches a cluster, the network, or an image: the fixtures are
copies of `recipes/ds4/`'s Dockerfile and patch files in a temporary tree.

Run:
    uv run python -B -m unittest tests.test_upgrade_picom
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "tools" / "upgrade-picom.sh"
RECIPES = REPO_ROOT / "recipes" / "ds4"
DOCKERFILES = ("Dockerfile.picom-ds41f", "Dockerfile.aneda-ds41f")

#: The script may not carry an RFC1918 literal or a fleet hostname: the build
#: node is an argument. Literals are assembled so this file's own text passes
#: the tracked-file address scan it mirrors.
RFC1918 = (
    re.compile(r"\b10\."),
    re.compile(r"\b192\.168\."),
    re.compile(r"\b172\.(?:1[6-9]|2\d|3[01])\."),
)
FLEET_HOST = re.compile(r"\bspark" + r"-(?:head|0[0-9])\b")

#: The same line shape the script's `sed` matches.
COPY_LINE = re.compile(r"^COPY (.*\.patch.*) /tmp/$")


def address_hits(text: str) -> list[str]:
    """`line: text` for every line carrying a private address or fleet hostname."""
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        if any(p.search(line) for p in RFC1918) or FLEET_HOST.search(line):
            hits.append(f"{n}: {line}")
    return hits


def patch_names(dockerfile: Path) -> list[str]:
    """The patch files its `COPY ... /tmp/` line names."""
    names = []
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        found = COPY_LINE.match(line)
        if found:
            names.extend(found.group(1).split())
    return names


def normalized_dockerfile(data: bytes) -> bytes:
    """The Dockerfile with the pin values blanked: the pin is written after the build.

    Without this a re-run would classify build after every pin, because the label
    names the bytes the image was built from and the pin then rewrites them.
    """
    data = re.sub(rb"^(ARG (?:ANEDA|PICOM)_REF=)[0-9a-f]{40}$", rb"\1",
                  data, flags=re.MULTILINE)
    return re.sub(rb"ds41f-[0-9a-f]{7,}", b"ds41f-", data)


def fingerprint_over(directory: Path, dockerfile: str) -> str:
    """The plan's formula, computed independently of the shell.

    `sha256sum <sorted names>` prints `<hex>  <name>` lines; the fingerprint is
    the sha256 of those lines. `LC_ALL=C sort` over names is byte order. The
    Dockerfile's own line hashes its pin-normalized bytes (normalized_dockerfile).
    """
    names = [dockerfile, *patch_names(directory / dockerfile)]
    names.sort(key=lambda name: name.encode())
    total = hashlib.sha256()
    for name in names:
        data = (directory / name).read_bytes()
        if name == dockerfile:
            data = normalized_dockerfile(data)
        digest = hashlib.sha256(data).hexdigest()
        total.update(f"{digest}  {name}\n".encode())
    return total.hexdigest()


def recompute_body(dockerfile: Path) -> str:
    """The Dockerfile's fingerprint RUN, `RUN ` stripped, continuations kept.

    Anchored on the `sed -n 's/^COPY` line and walked back to the RUN that
    starts it, so another `RUN set -eux` block in the same file cannot be
    mistaken for this one.
    """
    lines = dockerfile.read_text(encoding="utf-8").splitlines()
    sed = next(i for i, line in enumerate(lines) if "sed -n 's/^COPY" in line)
    start = next(i for i in range(sed, -1, -1) if lines[i].startswith("RUN "))
    body = []
    for line in lines[start:]:
        body.append(line)
        if not line.rstrip().endswith("\\"):
            break
    text = "\n".join(body)
    if not text.startswith("RUN "):
        raise AssertionError(f"{dockerfile.name}: fingerprint RUN not found")
    return text[len("RUN "):]


def fixture_tree(root: Path, dockerfile: str) -> None:
    """A checkout-shaped tree holding the script and one Dockerfile's series."""
    (root / "tools").mkdir(parents=True)
    (root / "recipes" / "ds4").mkdir(parents=True)
    tool = root / "tools" / "upgrade-picom.sh"
    shutil.copy2(SCRIPT, tool)
    tool.chmod(0o755)
    source = RECIPES / dockerfile
    shutil.copy2(source, root / "recipes" / "ds4" / dockerfile)
    for name in patch_names(source):
        shutil.copy2(RECIPES / name, root / "recipes" / "ds4" / name)


def run_tool(root: Path, *args: str, env_extra: dict[str, str] | None = None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PICOM_")}
    env.update(env_extra or {})
    return subprocess.run(
        ["bash", str(root / "tools" / "upgrade-picom.sh"), *args],
        capture_output=True, text=True, env=env, cwd=root)


def run_snippet(root: Path, dockerfile: str, build_sha: str | None):
    """Run the Dockerfile's recompute RUN with cwd at its build context."""
    context = root / "recipes" / "ds4"
    body = recompute_body(context / dockerfile)
    if "cd /tmp;" not in body:
        raise AssertionError("the recompute RUN no longer starts in /tmp; re-anchor this test")
    body = body.replace("cd /tmp;", f'cd "{context}";', 1)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if build_sha is not None:
        env["BUILD_SHA"] = build_sha
    # Dockerfile RUN executes under /bin/sh, not bash: test the same shell.
    return subprocess.run(["sh", "-c", body], capture_output=True, text=True, env=env)


class Fingerprint(unittest.TestCase):
    """The script prints the value the Python computation derives, for both images."""

    def test_print_fingerprint_matches_an_independent_computation(self):
        for dockerfile in DOCKERFILES:
            with self.subTest(dockerfile=dockerfile):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    fixture_tree(root, dockerfile)
                    out = run_tool(root, "--image", "picom" if "picom" in dockerfile
                                   else "aneda", "--print-fingerprint")
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertEqual(out.stdout.strip(), fingerprint_over(RECIPES, dockerfile))

    def test_a_pin_rewrite_does_not_change_it(self):
        """The pin is written after the build; the next dry-run must still say
        `already at target`, so the fingerprint cannot depend on the pin values."""
        for dockerfile in DOCKERFILES:
            with self.subTest(dockerfile=dockerfile):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    fixture_tree(root, dockerfile)
                    before = fingerprint_over(root / "recipes" / "ds4", dockerfile)
                    target = root / "recipes" / "ds4" / dockerfile
                    text = target.read_text()
                    text = re.sub(r"(?m)^(ARG (?:ANEDA|PICOM)_REF=)[0-9a-f]{40}$", r"\g<1>" + "a" * 40, text)
                    text = re.sub(r"ds41f-[0-9a-f]{7,}", "ds41f-abc1234", text)
                    target.write_text(text)
                    after = fingerprint_over(root / "recipes" / "ds4", dockerfile)
                    out = run_tool(root, "--image", "picom" if "picom" in dockerfile
                                   else "aneda", "--print-fingerprint")
                    snippet = run_snippet(root, dockerfile, after)
                self.assertEqual(before, after, dockerfile)
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertEqual(out.stdout.strip(), after)
                self.assertEqual(snippet.returncode, 0, snippet.stdout + snippet.stderr)

    def test_a_changed_patch_byte_changes_it(self):
        dockerfile = DOCKERFILES[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture_tree(root, dockerfile)
            before = run_tool(root, "--image", "picom", "--print-fingerprint")
            self.assertEqual(before.returncode, 0, before.stderr)
            patch = root / "recipes" / "ds4" / patch_names(RECIPES / dockerfile)[-1]
            with patch.open("ab") as handle:
                handle.write(b"\n# one byte\n")
            after = run_tool(root, "--image", "picom", "--print-fingerprint")
            computed = fingerprint_over(root / "recipes" / "ds4", dockerfile)
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertNotEqual(before.stdout, after.stdout, "a changed patch byte must move the pin")
        self.assertEqual(after.stdout.strip(), computed)

    def test_an_empty_patch_series_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            (root / "recipes" / "ds4").mkdir(parents=True)
            tool = root / "tools" / "upgrade-picom.sh"
            shutil.copy2(SCRIPT, tool)
            tool.chmod(0o755)
            (root / "recipes" / "ds4" / "Dockerfile.picom-ds41f").write_text(
                "FROM scratch\nCOPY Dockerfile.picom-ds41f /tmp/\n")
            out = run_tool(root, "--image", "picom", "--print-fingerprint")
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
        self.assertIn("no 'COPY <patches> /tmp/' line", out.stderr)


class RecomputeSnippet(unittest.TestCase):
    """The Dockerfile recomputes the script's value and refuses an empty or wrong one."""

    def test_the_snippet_accepts_the_computed_value(self):
        for dockerfile in DOCKERFILES:
            with self.subTest(dockerfile=dockerfile):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    fixture_tree(root, dockerfile)
                    expected = fingerprint_over(root / "recipes" / "ds4", dockerfile)
                    self.assertEqual(expected, fingerprint_over(RECIPES, dockerfile))
                    proc = run_snippet(root, dockerfile, expected)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_the_snippet_refuses_a_wrong_or_empty_value(self):
        dockerfile = DOCKERFILES[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture_tree(root, dockerfile)
            wrong = "0" * 64
            for label, value in (("wrong", wrong), ("empty", None), ("empty-string", "")):
                with self.subTest(label=label):
                    self.assertNotEqual(run_snippet(root, dockerfile, value).returncode, 0)

    def test_the_snippet_derives_its_names_from_the_copy_line(self):
        """A hard-named list would drift when the series changes; the COPY line cannot."""
        for dockerfile in DOCKERFILES:
            with self.subTest(dockerfile=dockerfile):
                body = recompute_body(RECIPES / dockerfile)
                self.assertIn("sed -n 's/^COPY", body)
                self.assertIn(dockerfile, body)
                self.assertIn("test -n \"${BUILD_SHA}\"", body)
                self.assertIn('test "${actual}" = "${BUILD_SHA}"', body)


class ScriptHygiene(unittest.TestCase):
    def test_carries_no_private_address_or_fleet_hostname(self):
        self.assertEqual(address_hits(SCRIPT.read_text(encoding="utf-8")), [])

    def test_the_build_uses_the_target_commit_not_the_dockerfile_default(self):
        """The series relative to the target must not be applied to the old pin.

        The Dockerfile's ARG still names the previous pin until the pin write,
        so the build has to override it with the resolved target commit.
        """
        self.assertIn("--build-arg '$REF_VAR=$COMMIT'",
                      SCRIPT.read_text(encoding="utf-8"))

    def test_is_strict_and_takes_the_host_as_an_argument(self):
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("set -euo pipefail", text)
        self.assertIn("--host) [ $# -ge 2 ]", text)
        self.assertIn("flock -n 9", text)
        for code in ("exit 2", "exit 3", "exit 4"):
            self.assertIn(code, text)


class NegativeControls(unittest.TestCase):
    """The address scan and the drift check must be shown to fire."""

    def test_address_scan_fires_on_a_mutated_copy(self):
        planted = SCRIPT.read_text(encoding="utf-8") + "\n# drill " + "192." + "168.1.31\n"
        self.assertEqual(address_hits(SCRIPT.read_text(encoding="utf-8")), [])
        self.assertTrue(address_hits(planted), "the scan must catch an RFC1918 literal")
        self.assertTrue(address_hits("# " + "spark" + "-04\n"),
                        "the scan must catch a fleet hostname")

    def test_fingerprint_drift_is_refused(self):
        """One patch byte moved: the old fingerprint must fail the build stage."""
        dockerfile = DOCKERFILES[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture_tree(root, dockerfile)
            before = fingerprint_over(root / "recipes" / "ds4", dockerfile)
            patch = root / "recipes" / "ds4" / patch_names(RECIPES / dockerfile)[0]
            with patch.open("ab") as handle:
                handle.write(b"\n")
            after = fingerprint_over(root / "recipes" / "ds4", dockerfile)
            self.assertNotEqual(before, after)
            stale = run_snippet(root, dockerfile, before)
            fresh = run_snippet(root, dockerfile, after)
        self.assertNotEqual(stale.returncode, 0,
                            "a series that changed must not pass under the old fingerprint")
        self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)


def install_stubs(bindir: Path, stubs: dict[str, str]) -> None:
    bindir.mkdir()
    for name, body in stubs.items():
        path = bindir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)


def run_stubbed(root: Path, bindir: Path, args: list[str],
                env_extra: dict[str, str]) -> subprocess.CompletedProcess:
    """Run the tree's script with the stub toolchain first on PATH."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PICOM_", "UPGRADE_PICOM_", "FAKE_"))}
    env["PATH"] = f"{bindir}:{env['PATH']}"
    # The script's flock lives under ${TMPDIR}; a real upgrade may hold the
    # shared /tmp one, which must not fail this test.
    tmpdir = root / "tmpdir"
    tmpdir.mkdir(exist_ok=True)
    env["TMPDIR"] = str(tmpdir)
    env["FAKE_REAL_PYTHON"] = sys.executable
    env.update(env_extra)
    return subprocess.run(
        ["bash", str(root / "tools" / "upgrade-picom.sh"), *args],
        capture_output=True, text=True, env=env, cwd=root)


class PinPhase(unittest.TestCase):
    """The pin write is all-or-nothing against the real sites.

    Runs the real script in a temp tree with the host-side tools stubbed, so the
    pin phase is the shipped one, not a copy. The failure is injected through the
    script's own `UPGRADE_PICOM_STAGE_FAIL` hook at the last site (the README),
    after the Dockerfile and both recipes were already staged.
    """

    COMMIT = "22a39ac236d497d0465cfcfebeff11f02b76818f"
    DIGEST = "0123456789abcdef" * 4
    TAG_SHA = "fedcba9876543210fedcba9876543210fedcba98"
    SITES = (
        "Dockerfile.picom-ds41f",
        "deepseek-v4.1-flash-1017-picom-tp4-1m.yaml",
        "deepseek-v4.1-flash-1017-picom-tp4-1m-oea.yaml",
        "README.md",
    )

    #: Host-side tools, stubbed: the build/probe/push happen "on the node".
    GH_STUB = """#!/bin/sh
case "$*" in
  *"/releases/latest"*) printf 'v2.0\\n' ;;
  *"/git/ref/tags/v2.0") printf '{"object":{"type":"tag","sha":"%s"}}\\n' "$FAKE_TAGSHA" ;;
  *"/git/tags/"*) printf '%s\\n' "$FAKE_COMMIT" ;;
  *"/compare/"*) printf 'ahead\\n' ;;
  *"auth status"*) exit 0 ;;
  *) exit 1 ;;
esac
"""
    SSH_STUB = """#!/bin/sh
while [ $# -gt 0 ]; do
  case $1 in
    -o) shift 2 ;;
    -*) shift ;;
    *) shift; break ;;
  esac
done
cmd="$*"
case "$cmd" in
  'docker version'*) printf '25.0.0\\n' ;;
  'uname -m') printf 'aarch64\\n' ;;
  'docker info'*) printf '/var/lib/docker\\n' ;;
  'df -Pk'*) printf '/dev/fake 1 1 1073741824 1%% /var/lib/docker\\n' ;;
  'mktemp -d'*) mkdir -p "$FAKE_REMOTE/tmp"; printf '%s\\n' "$FAKE_REMOTE/tmp" ;;
  'tar -C'*) sh -c "$cmd" ;;
  *"docker build"*) : ;;
  'docker run'*) cat >/dev/null; printf 'probes-ok\\n' ;;
  *"'{{json .Config.Labels}}'"*) printf '{"littlecedar.build-sha":"%s","org.opencontainers.image.description":"engine@%s","org.opencontainers.image.licenses":"MIT"}\\n' "$FAKE_F" "$FAKE_COMMIT" ;;
  'docker image inspect'*) exit 1 ;;
  'docker push'*) printf 'digest: sha256:%s\\n' "$FAKE_DIGEST" ;;
  'rm -rf'*) sh -c "$cmd" ;;
  *) printf 'ssh-stub: unhandled: %s\\n' "$cmd" >&2; exit 1 ;;
esac
"""
    #: Registry reads are stubbed: a missing tag is a normal classification
    #: miss, and the version tests feed labels and a resolved digest through env.
    PYTHON_STUB = """#!/bin/sh
case "${1:-} ${2:-}" in
  "- labels")
    if [ -n "${FAKE_LABELS:-}" ]; then printf '%s\\n' "$FAKE_LABELS"; exit 0; fi
    exit 1 ;;
  "- digest")
    if [ -n "${FAKE_DIGEST_REF:-}" ]; then printf '%s\\n' "$FAKE_DIGEST_REF"; exit 0; fi
    exit 1 ;;
esac
exec "$FAKE_REAL_PYTHON" "$@"
"""
    DOCKER_STUB = "#!/bin/sh\nexit 0\n"
    CURL_STUB = "#!/bin/sh\nprintf '200\\n'\n"
    UV_STUB = "#!/bin/sh\nexit 0\n"

    def _tree(self, root: Path) -> Path:
        """A checkout-shaped tree holding the real pin sites and the real script."""
        persist = root / "recipes" / "ds4"
        persist.mkdir(parents=True)
        (root / "tools").mkdir()
        tool = root / "tools" / "upgrade-picom.sh"
        shutil.copy2(SCRIPT, tool)
        tool.chmod(0o755)
        dockerfile = persist / "Dockerfile.picom-ds41f"
        shutil.copy2(RECIPES / dockerfile.name, dockerfile)
        for name in self.SITES[1:]:
            shutil.copy2(RECIPES / name, persist / name)
        for name in patch_names(dockerfile):
            shutil.copy2(RECIPES / name, persist / name)
        subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "fixture"], check=True, capture_output=True)
        return persist

    def _stubs(self, bindir: Path) -> None:
        install_stubs(bindir, {"gh": self.GH_STUB, "ssh": self.SSH_STUB,
                               "python3": self.PYTHON_STUB, "docker": self.DOCKER_STUB,
                               "curl": self.CURL_STUB, "uv": self.UV_STUB})

    def _run(self, root: Path, bindir: Path, env_extra: dict[str, str] | None = None,
             dry_run: bool = False):
        env_extra = dict(env_extra or {})
        env_extra.setdefault("FAKE_REMOTE", str(root / "remote"))
        env_extra.setdefault("FAKE_F", fingerprint_over(root / "recipes" / "ds4",
                                                        "Dockerfile.picom-ds41f"))
        env_extra.setdefault("FAKE_COMMIT", self.COMMIT)
        env_extra.setdefault("FAKE_TAGSHA", self.TAG_SHA)
        env_extra.setdefault("FAKE_DIGEST", self.DIGEST)
        args = ["--image", "picom", "--host", "build.example"]
        if dry_run:
            args.append("--dry-run")
        return run_stubbed(root, bindir, args, env_extra)

    def test_dry_run_names_the_commit_tag(self):
        """Picom stays commit-tagged: the tag names ds41f-<short7>, not a version."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            bindir = root / "bin"
            self._stubs(bindir)
            proc = self._run(root, bindir, dry_run=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("tag ghcr.io/littlecedar/dgx-picom-ds41f:ds41f-22a39ac", proc.stdout)
        self.assertIn("classification build", proc.stdout)

    def _before(self, persist: Path) -> dict[str, bytes]:
        return {name: (persist / name).read_bytes() for name in self.SITES}

    def _assert_unchanged(self, persist: Path, before: dict[str, bytes]) -> None:
        for name, data in before.items():
            self.assertEqual((persist / name).read_bytes(), data, f"{name} changed")
        self.assertEqual(list(persist.glob(".upgrade-picom.*")), [],
                         "a staged temp file was left behind")

    def test_a_failing_site_leaves_every_file_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            persist = self._tree(root)
            bindir = root / "bin"
            self._stubs(bindir)
            before = self._before(persist)
            proc = self._run(root, bindir, {
                "UPGRADE_PICOM_STAGE_FAIL": str(persist / "README.md")})
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("pin write failed", proc.stderr)
            self.assertIn("simulated write failure", proc.stderr)
            self._assert_unchanged(persist, before)

    def test_without_the_failure_every_site_changes(self):
        """Negative control: the same run, hook removed, pins all four files."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            persist = self._tree(root)
            bindir = root / "bin"
            self._stubs(bindir)
            before = self._before(persist)
            proc = self._run(root, bindir)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("pinned: Dockerfile.picom-ds41f", proc.stdout)
            dockerfile = (persist / "Dockerfile.picom-ds41f").read_text()
            self.assertEqual(dockerfile.count(f"ARG PICOM_REF={self.COMMIT}"), 2)
            self.assertIn(f"ds41f-{self.COMMIT[:7]}", dockerfile)
            for name in self.SITES[1:3]:
                self.assertIn(f"@sha256:{self.DIGEST}", (persist / name).read_text(), name)
            self.assertIn(f"sha256:{self.DIGEST[:8]}…", (persist / "README.md").read_text())
            self.assertEqual(list(persist.glob(".upgrade-picom.*")), [])
            self.assertNotEqual((persist / "README.md").read_bytes(), before["README.md"])


class AnedaVersion(unittest.TestCase):
    """Aneda is tagged by recipes/ds4/aneda.version, not by the commit."""

    GH_STUB = PinPhase.GH_STUB
    SSH_STUB = PinPhase.SSH_STUB
    PYTHON_STUB = PinPhase.PYTHON_STUB
    DOCKER_STUB = PinPhase.DOCKER_STUB
    CURL_STUB = PinPhase.CURL_STUB
    UV_STUB = PinPhase.UV_STUB
    VERSION = (RECIPES / "aneda.version").read_text(encoding="utf-8").strip()
    SITES = (
        "Dockerfile.aneda-ds41f",
        "deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml",
        "deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml",
        "deepseek-v4.1-flash-1214-aneda-tp4-1m.yaml",
        "deepseek-v4.1-flash-1214-aneda-tp4-1m-oea.yaml",
        "README.md",
        "aneda.version",
    )

    def _tree(self, root: Path) -> Path:
        persist = root / "recipes" / "ds4"
        persist.mkdir(parents=True)
        (root / "tools").mkdir()
        tool = root / "tools" / "upgrade-picom.sh"
        shutil.copy2(SCRIPT, tool)
        tool.chmod(0o755)
        dockerfile = persist / "Dockerfile.aneda-ds41f"
        shutil.copy2(RECIPES / dockerfile.name, dockerfile)
        for name in self.SITES[1:]:
            shutil.copy2(RECIPES / name, persist / name)
        for name in patch_names(dockerfile):
            shutil.copy2(RECIPES / name, persist / name)
        subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "fixture"], check=True, capture_output=True)
        return persist

    def _stubs(self, bindir: Path) -> None:
        install_stubs(bindir, {"gh": self.GH_STUB, "ssh": self.SSH_STUB,
                               "python3": self.PYTHON_STUB, "docker": self.DOCKER_STUB,
                               "curl": self.CURL_STUB, "uv": self.UV_STUB})

    @staticmethod
    def _commit(persist: Path) -> str:
        text = (persist / "Dockerfile.aneda-ds41f").read_text(encoding="utf-8")
        return re.search(r"^ARG ANEDA_REF=([0-9a-f]{40})$", text, re.MULTILINE).group(1)

    def _labels(self, persist: Path, version: str) -> str:
        """What the built digest's config labels would answer for this tree."""
        return "\n".join([
            fingerprint_over(persist, "Dockerfile.aneda-ds41f"),
            f"engine@{self._commit(persist)}",
            "MIT",
            version,
        ])

    def _run(self, root: Path, bindir: Path, persist: Path, labels: str | None = None):
        extra = {
            "FAKE_REMOTE": str(root / "remote"),
            "FAKE_COMMIT": self._commit(persist),
            "FAKE_TAGSHA": "f" * 40,
            "FAKE_DIGEST_REF": "sha256:" + "a" * 64,
        }
        if labels is not None:
            extra["FAKE_LABELS"] = labels
        return run_stubbed(root, bindir, ["--image", "aneda", "--dry-run"], extra)

    @staticmethod
    def _commit_all(root: Path) -> None:
        """The script refuses a dirty recipes/ds4; a fixture edit must be committed."""
        subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qam", "fixture edit"], check=True, capture_output=True)

    def test_a_malformed_version_file_refuses(self):
        for bad in ("2.0\n", "2.0.0\n2.0.1\n", "v2.0.0\n"):
            with self.subTest(version=bad):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    persist = self._tree(root)
                    bindir = root / "bin"
                    self._stubs(bindir)
                    (persist / "aneda.version").write_text(bad, encoding="utf-8")
                    self._commit_all(root)
                    proc = self._run(root, bindir, persist)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("aneda.version", proc.stderr)
                self.assertIn("must hold exactly one line", proc.stderr)

    def test_the_version_is_the_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            persist = self._tree(root)
            bindir = root / "bin"
            self._stubs(bindir)
            proc = self._run(root, bindir, persist)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"tag ghcr.io/littlecedar/aneda:{self.VERSION}", proc.stdout)
        self.assertIn("classification build", proc.stdout)

    def test_a_version_bump_flips_already_at_target_to_build(self):
        """The commit and the series are unchanged; only the version file moved."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            persist = self._tree(root)
            bindir = root / "bin"
            self._stubs(bindir)
            labels = self._labels(persist, self.VERSION)
            before = self._run(root, bindir, persist, labels=labels)
            self.assertEqual(before.returncode, 0, before.stdout + before.stderr)
            self.assertIn("already at target", before.stdout)

            (persist / "aneda.version").write_text("2.0.2\n", encoding="utf-8")
            self._commit_all(root)
            after = self._run(root, bindir, persist, labels=labels)
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
        self.assertIn("classification build (tag ghcr.io/littlecedar/aneda:2.0.2)",
                      after.stdout)


if __name__ == "__main__":
    unittest.main()

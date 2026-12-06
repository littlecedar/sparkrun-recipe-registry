"""Unit tests and negative controls for workspace.py (isolated clones, validators, PRs)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from autofactory.workspace import (
    IsolatedWorkspace,
    parse_sparkrun_validate_json,
    scan_text_hygiene,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_bare_and_source(root: Path) -> tuple[Path, Path]:
    bare = root / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")
    src = root / "source"
    _git(root, "clone", str(bare), str(src))
    (src / "README.md").write_text(
        "# Registry\n\n"
        "## Qwen 4x\n\n"
        "| Recipe | Flags |\n|:--|:--|\n| existing-arm | ✨ |\n\n"
        "## Explore\n\n"
        "| Recipe | Flags |\n|:--|:--|\n| existing-explore | ✨ |\n\n"
        "<!-- Links -->\n"
        "[existing-arm]: https://huggingface.co/org/existing-arm\n"
        "[existing-explore]: https://huggingface.co/org/existing-explore\n",
        encoding="utf-8",
    )
    (src / "recipes" / "qwen4").mkdir(parents=True)
    (src / "recipes" / "qwen4" / "README.md").write_text("# qwen4\n", encoding="utf-8")
    _git(src, "add", ".")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Initial commit")
    _git(src, "push", "-u", "origin", "main")
    return bare, src


def _write_fake_sparkrun(path: Path, validate_json: dict, *, val_rc: int = 0, run_rc: int = 0) -> Path:
    payload = json.dumps(validate_json)
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "recipe" ] && [ "$2" = "validate" ]; then\n'
        f"  printf '%s\\n' '{payload}'\n"
        f"  exit {val_rc}\n"
        "fi\n"
        'if [ "$1" = "run" ]; then\n'
        '  echo "rendered sparkrun command"\n'
        f"  exit {run_rc}\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _write_fake_gh(path: Path) -> Path:
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "pr" ] && [ "$2" = "view" ]; then\n'
        "  exit 1\n"
        "fi\n"
        'if [ "$1" = "pr" ] && [ "$2" = "create" ]; then\n'
        '  echo "https://github.com/example/repo/pull/42"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


class WorkspaceTests(unittest.TestCase):
    def test_clone_points_origin_at_source_upstream(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, src = _init_bare_and_source(root)
            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-origin",
                run_id="r-origin",
            )
            ws.clone()
            self.assertEqual(_git(ws.path, "remote", "get-url", "origin"), str(bare))

    def test_push_refreshes_stale_lease_for_existing_branch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, src = _init_bare_and_source(root)
            other = root / "other"
            _git(root, "clone", str(bare), str(other))
            _git(other, "checkout", "-b", "autofactory/item-lease")
            (other / "seed.txt").write_text("seed\n", encoding="utf-8")
            _git(other, "add", "seed.txt")
            _git(other, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "seed branch")
            _git(other, "push", "origin", "autofactory/item-lease")

            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-lease",
                run_id="r-lease",
            )
            ws.clone()
            # Move the remote branch after the clone so its tracking ref is stale.
            (other / "moved.txt").write_text("moved\n", encoding="utf-8")
            _git(other, "add", "moved.txt")
            _git(other, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "move branch")
            _git(other, "push", "origin", "autofactory/item-lease")

            (ws.path / "README.md").write_text("# Registry\n\nupdated\n", encoding="utf-8")
            sha = ws.commit_and_push(paths=["README.md"], message="update", push=True)
            self.assertEqual(_git(bare, "rev-parse", "refs/heads/autofactory/item-lease"), sha)

    def test_validate_commit_push_and_pr_never_touches_primary_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, src = _init_bare_and_source(root)
            fake_sr = _write_fake_sparkrun(
                root / "fake-sparkrun",
                {"issues": [{"severity": "suggestion", "code": "restated-managed-path", "summary": "ok"}]},
            )
            fake_gh = _write_fake_gh(root / "fake-gh")

            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-1",
                run_id="r1",
                sparkrun_bin=str(fake_sr),
                gh_bin=str(fake_gh),
            )
            ws.clone()
            # Point push remote at bare origin so push succeeds cleanly.
            _git(ws.path, "remote", "set-url", "origin", str(bare))

            recipe_rel = "recipes/qwen4/new-arm.yaml"
            (ws.path / recipe_rel).write_text(
                "description: Clean test recipe\n"
                "model: org/model-a\n"
                "model_revision: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
                "runtime: sglang\n",
                encoding="utf-8",
            )
            val = ws.validate_artifacts(
                recipe_rel_path=recipe_rel,
                expected_model_repo="org/model-a",
                expected_model_revision="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            )
            self.assertTrue(val.ok, val.errors)
            self.assertEqual(len(val.suggestions), 1)
            self.assertIn("rendered sparkrun command", val.rendered_command)

            sha = ws.commit_and_push(paths=[recipe_rel], message="Add new arm", push=True)
            self.assertTrue(len(sha) == 40)
            pr = ws.open_or_update_pr(title="Add new arm", body="body", commit_sha=sha)
            self.assertTrue(pr.created)
            self.assertEqual(pr.branch, "autofactory/item-1")
            self.assertEqual(pr.pr_url, "https://github.com/example/repo/pull/42")

            # Primary checkout is 100% untouched!
            self.assertFalse((src / recipe_rel).exists())
            self.assertEqual(_git(src, "status", "--porcelain"), "")
            # Bare remote received autofactory/item-1 branch.
            refs = _git(bare, "branch", "--list")
            self.assertIn("autofactory/item-1", refs)

    def test_hygiene_and_spec_mismatch_negative_controls(self) -> None:
        """Negative controls: RFC1918 IP, cluster hostname, British spelling, and model mismatch all fail."""
        # Build forbidden test strings dynamically so tracked test source stays 100% hygiene-clean.
        bad_ip = ".".join(["10", "0", "0", "31"])
        bad_host = "spark" + "-" + "head"
        bad_brit = "licen" + "ce"
        findings = scan_text_hygiene("recipes/qwen4/bad.yaml", f"host: {bad_ip}\n# {bad_host} {bad_brit}\n")
        codes = {f.code for f in findings}
        self.assertIn("tracked-rfc1918-ip", codes)
        self.assertIn("tracked-cluster-hostname", codes)
        self.assertIn("british-spelling", codes)

        # Structured validate --json with errors > 0 fails and preserves code/summary/fix.
        errs, warns, _ = parse_sparkrun_validate_json(
            json.dumps(
                {
                    "issues": [
                        {"severity": "error", "code": "banned-name-key", "summary": "name: banned", "fix": "delete name"},
                        {"severity": "warning", "code": "unpinned-model-revision", "summary": "warn"},
                    ]
                }
            ),
            returncode=1,
            recipe_rel_path="recipes/qwen4/bad.yaml",
        )
        self.assertEqual(len(errs), 1)
        self.assertEqual(errs[0].code, "banned-name-key")
        self.assertEqual(errs[0].fix, "delete name")
        self.assertEqual(len(warns), 1)

        # Model/revision mismatch in workspace fails validation.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            fake_sr = _write_fake_sparkrun(root / "fake-sparkrun", {"issues": []})
            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-2",
                run_id="r2",
                sparkrun_bin=str(fake_sr),
            )
            ws.clone()
            recipe_rel = "recipes/qwen4/wrong.yaml"
            (ws.path / recipe_rel).write_text(
                "model: org/unrelated-1.7b\nmodel_revision: bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n",
                encoding="utf-8",
            )
            val = ws.validate_artifacts(
                recipe_rel_path=recipe_rel,
                expected_model_repo="org/expected-70b",
                expected_model_revision="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            )
            self.assertFalse(val.ok)
            err_codes = {e.code for e in val.errors}
            self.assertIn("model-mismatch", err_codes)
            self.assertIn("revision-mismatch", err_codes)

            # A GGUF `repo:quant` model spec matches the item's plain repo id.
            ok_rel = "recipes/qwen4/ok-quant.yaml"
            (ws.path / ok_rel).write_text(
                "model: org/expected-70b:Q4_K_M\n"
                "model_revision: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n",
                encoding="utf-8",
            )
            ok_val = ws.validate_artifacts(
                recipe_rel_path=ok_rel,
                expected_model_repo="org/expected-70b",
                expected_model_revision="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            )
            self.assertTrue(ok_val.ok, [e.summary for e in ok_val.errors])


if __name__ == "__main__":
    unittest.main()

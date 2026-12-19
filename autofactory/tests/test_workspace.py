"""Unit tests and negative controls for workspace.py (isolated clones, validators, PRs)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import tempfile
import unittest

from autofactory.workspace import (
    IsolatedWorkspace,
    WorkspaceError,
    ensure_engine_tool_choice_flags,
    parse_sparkrun_validate_json,
    run_recipe_validate,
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
        '  echo "rendered sparkrun command: $@"\n'
        f"  exit {run_rc}\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _write_host_check_sparkrun(path: Path, min_hosts: int) -> Path:
    """Fake sparkrun that fails a dry run when the -H host list is too short."""
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "recipe" ] && [ "$2" = "validate" ]; then\n'
        '  printf \'%s\\n\' \'{"issues": []}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "run" ]; then\n'
        '  hosts=""\n'
        "  while [ $# -gt 0 ]; do\n"
        '    if [ "$1" = "-H" ]; then shift; hosts="$1"; fi\n'
        "    shift\n"
        "  done\n"
        '  n=$(printf \'%s\\n\' "$hosts" | tr \',\' \'\\n\' | wc -l)\n'
        f'  if [ "$n" -lt {int(min_hosts)} ]; then\n'
        '    echo "no free capacity for a solo (1-node) run" >&2\n'
        "    exit 1\n"
        "  fi\n"
        '  echo "rendered $hosts"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _write_warning_sparkrun(path: Path, *, run_rc: int, run_err: str = "") -> Path:
    """Fake sparkrun whose dry run warns about the unauthenticated Hub, then decides."""
    error_line = f'  echo "{run_err}" >&2\n' if run_err else ""
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "recipe" ] && [ "$2" = "validate" ]; then\n'
        '  printf \'%s\\n\' \'{"issues": []}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "run" ]; then\n'
        '  echo "Warning: You are sending unauthenticated requests to the HF Hub. Please set a HF_TOKEN to enable higher rate limits and faster downloads." >&2\n'
        f"{error_line}"
        '  echo "rendered sparkrun command: $@"\n'
        f"  exit {run_rc}\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _write_fake_gh_view(path: Path, payload: dict) -> Path:
    """Fake gh whose `pr view` returns a cached GitHub state payload."""
    body = json.dumps(payload)
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "pr" ] && [ "$2" = "view" ]; then\n'
        f"  printf '%s\\n' '{body}'\n"
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "pr" ] && [ "$2" = "edit" ]; then\n'
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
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

    def test_commit_and_push_refuses_what_the_repo_hook_rejects(self) -> None:
        """A factory message is a commit message: the clone's own hook decides, not a copy."""
        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _bare, src = _init_bare_and_source(root)
            (src / ".githooks").mkdir()
            shutil.copy2(repo_root / ".githooks" / "commit-msg",
                         src / ".githooks" / "commit-msg")
            (src / ".githooks" / "commit-msg").chmod(0o755)
            _git(src, "add", ".githooks/commit-msg")
            _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit",
                 "-m", "Add the commit-msg hook to the fixture source")
            _git(src, "push", "origin", "main")

            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-hook",
                run_id="r-hook",
            )
            ws.clone()
            (ws.path / "README.md").write_text("# Registry\n\nupdated\n", encoding="utf-8")
            with self.assertRaises(WorkspaceError) as caught:
                ws.commit_and_push(paths=["README.md"], message="update", push=False)
            self.assertIn("floor is 20", str(caught.exception))
            # Control: the staged change is committed by a message the hook accepts.
            sha = ws.commit_and_push(
                paths=["README.md"],
                message="Update the fixture readme for the hook check",
                push=False,
            )
            self.assertEqual(len(sha), 40)

    def test_resume_branch_clones_and_pushes_the_existing_pr_branch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, src = _init_bare_and_source(root)
            other = root / "other"
            _git(root, "clone", str(bare), str(other))
            _git(other, "checkout", "-b", "autofactory/item-pr")
            (other / "fix.txt").write_text("fix\n", encoding="utf-8")
            _git(other, "add", "fix.txt")
            _git(other, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "fix")
            _git(other, "push", "origin", "autofactory/item-pr")
            tip = _git(bare, "rev-parse", "refs/heads/autofactory/item-pr")

            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-merge-fix-pr-9",
                run_id="r-fix",
                branch_name="autofactory/item-pr",
                resume_branch=True,
            )
            ws.clone()

            self.assertEqual(_git(ws.path, "rev-parse", "HEAD"), tip)
            (ws.path / "fix.txt").write_text("fix\nfollow-up\n", encoding="utf-8")
            sha = ws.commit_and_push(
                paths=["fix.txt"], message="repair the PR", push=True
            )
            self.assertEqual(
                _git(bare, "rev-parse", "refs/heads/autofactory/item-pr"), sha
            )
            self.assertEqual(
                _git(bare, "rev-parse", "refs/heads/main"),
                _git(src, "rev-parse", "refs/heads/main"),
                "main is untouched by the in-place repair",
            )

    def test_resume_branch_publishes_rebased_clean_head(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, src = _init_bare_and_source(root)
            other = root / "other"
            _git(root, "clone", str(bare), str(other))
            _git(other, "checkout", "-b", "autofactory/item-sync")
            (other / "fix.txt").write_text("fix\n", encoding="utf-8")
            _git(other, "add", "fix.txt")
            _git(other, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "fix")
            _git(other, "push", "origin", "autofactory/item-sync")
            old_tip = _git(bare, "rev-parse", "refs/heads/autofactory/item-sync")

            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-merge-fix-pr-sync",
                run_id="r-sync",
                branch_name="autofactory/item-sync",
                resume_branch=True,
            )
            ws.clone()
            # The agent already committed the fix; main moves before publish.
            _git(other, "checkout", "main")
            new_main = self._move_main(root, bare, "main.txt", "main\n")

            sha = ws.commit_and_push(
                paths=["fix.txt"], message="republish the synced branch", push=True
            )
            self.assertNotEqual(sha, old_tip)
            self.assertEqual(
                _git(bare, "rev-parse", "refs/heads/autofactory/item-sync"), sha
            )
            self.assertEqual(
                _git(ws.path, "rev-list", "--count", f"{new_main}..HEAD"), "1"
            )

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

    def test_run_recipe_validate_folds_in_the_tracked_text_guards(self) -> None:
        bad_brit = "licen" + "ce"
        with TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "recipes").mkdir()
            (repo / "recipes" / "bad.yaml").write_text(f"# {bad_brit} caveat\n")
            (repo / "recipes" / "ok.yaml").write_text("# fine\n")
            fake = _write_fake_sparkrun(repo / "fake-sr", {"issues": []})
            errors, _, _ = run_recipe_validate(str(fake), repo, "recipes/bad.yaml")
            self.assertEqual([e.code for e in errors], ["british-spelling"])
            self.assertEqual(errors[0].line, 1)
            # Negative control: a clean recipe passes the same screen.
            errors, _, _ = run_recipe_validate(str(fake), repo, "recipes/ok.yaml")
            self.assertEqual(errors, [])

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

    def test_custom_code_checkpoint_needs_trust_remote_code(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            fake_sr = _write_fake_sparkrun(root / "fake-sparkrun", {"issues": []})
            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-trc",
                run_id="r-trc",
                sparkrun_bin=str(fake_sr),
            )
            ws.clone()
            rel = "recipes/qwen4/custom-code.yaml"
            body = "model: org/model-a\nruntime: vllm\ncommand: vllm serve {model} --port 8000\n"
            (ws.path / rel).write_text(body, encoding="utf-8")

            missing = ws.validate_artifacts(recipe_rel_path=rel, requires_remote_code=True)
            self.assertEqual([e.code for e in missing.errors], ["missing-trust-remote-code"])
            # Without the fit signal the same recipe is accepted.
            self.assertTrue(ws.validate_artifacts(recipe_rel_path=rel).ok)

            (ws.path / rel).write_text(
                body.replace("--port", "--trust-remote-code --port"), encoding="utf-8"
            )
            ok = ws.validate_artifacts(recipe_rel_path=rel, requires_remote_code=True)
            self.assertTrue(ok.ok, [e.summary for e in ok.errors])

            # A non-engine serve command (e.g. a mod's python server) never takes the flag.
            script_rel = "recipes/rag/script.yaml"
            (ws.path / script_rel).parent.mkdir(parents=True)
            (ws.path / script_rel).write_text(
                "model: org/model-a\nruntime: vllm\ncommand: python /workspace/mods/x/server.py --port 8010\n",
                encoding="utf-8",
            )
            script_val = ws.validate_artifacts(recipe_rel_path=script_rel, requires_remote_code=True)
            self.assertTrue(script_val.ok, [e.summary for e in script_val.errors])

    def test_tool_call_checkpoint_needs_auto_tool_choice_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            fake_sr = _write_fake_sparkrun(root / "fake-sparkrun", {"issues": []})
            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-tool",
                run_id="r-tool",
                sparkrun_bin=str(fake_sr),
            )
            ws.clone()
            rel = "recipes/qwen4/tool-arm.yaml"
            body = (
                "model: org/model-a\n"
                "runtime: vllm\n"
                "command: >\n"
                "  vllm serve {model}\n"
                "  --port 8000\n"
                "  --trust-remote-code\n"
            )
            path = ws.path / rel
            path.write_text(body, encoding="utf-8")

            missing = ws.validate_artifacts(recipe_rel_path=rel, tool_call_parser="qwen4")
            self.assertEqual([e.code for e in missing.errors], ["missing-tool-call-parser"])
            # Without the fit signal the same recipe is accepted.
            self.assertTrue(ws.validate_artifacts(recipe_rel_path=rel).ok)

            injected = ensure_engine_tool_choice_flags(body, "qwen4")
            self.assertIn("--enable-auto-tool-choice --tool-call-parser qwen4", injected)
            self.assertEqual(ensure_engine_tool_choice_flags(injected, "qwen4"), injected)
            # No parser signal means no flags; a non-engine command never takes them.
            self.assertEqual(ensure_engine_tool_choice_flags(body, ""), body)
            script = body.replace("vllm serve {model}", "python mods/x/server.py")
            self.assertEqual(ensure_engine_tool_choice_flags(script, "qwen4"), script)

            path.write_text(injected, encoding="utf-8")
            ok = ws.validate_artifacts(recipe_rel_path=rel, tool_call_parser="qwen4")
            self.assertTrue(ok.ok, [e.summary for e in ok.errors])
            # A parser that does not read the checkpoint's format is a defect too.
            path.write_text(injected.replace("qwen4", "hermes"), encoding="utf-8")
            wrong = ws.validate_artifacts(recipe_rel_path=rel, tool_call_parser="qwen4")
            self.assertEqual([e.code for e in wrong.errors], ["missing-tool-call-parser"])

    def test_dry_run_renders_the_items_node_set(self) -> None:
        """A TP2 arm (the live MiMo item's shape) must not be checked as a 1-node run."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            fake_sr = _write_host_check_sparkrun(root / "fake-sparkrun", min_hosts=2)
            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-mimo-tp2",
                run_id="r-tp2",
                sparkrun_bin=str(fake_sr),
            )
            ws.clone()
            rel = "recipes/explore/mimo-v2.6-flash-rl-nvfp4-tp2.yaml"
            (ws.path / rel).parent.mkdir(parents=True, exist_ok=True)
            (ws.path / rel).write_text(
                "model: org/mimo\nmodel_revision: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n",
                encoding="utf-8",
            )
            # Old behaviour: one placeholder host -> capacity refusal.
            one = ws.validate_artifacts(recipe_rel_path=rel, render_nodes=1)
            self.assertFalse(one.ok)
            self.assertIn("no free capacity", one.errors[0].summary)
            # Item node set: the same recipe renders.
            two = ws.validate_artifacts(recipe_rel_path=rel, render_nodes=2)
            self.assertTrue(two.ok, [e.summary for e in two.errors])
            self.assertIn("198.51.100.31,198.51.100.32", two.rendered_command)

    def test_advisory_hub_warning_is_not_a_render_failure(self) -> None:
        """item-5fccc968600a: stderr's HF warning must not decide or describe the verdict."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-hf-warning",
                run_id="r-hf",
                sparkrun_bin=str(_write_warning_sparkrun(root / "fake-sparkrun", run_rc=0)),
            )
            ws.clone()
            rel = "recipes/qwen4/warn-arm.yaml"
            (ws.path / rel).write_text("model: org/model-a\nruntime: vllm\n", encoding="utf-8")

            # A valid render exits 0 with the warning on stderr: accepted.
            ok = ws.validate_artifacts(recipe_rel_path=rel)
            self.assertTrue(ok.ok, [e.summary for e in ok.errors])
            self.assertIn("rendered sparkrun command", ok.rendered_command)

            # Negative control: a real failure after the same warning still fails,
            # and the finding reports the error, never the warning.
            ws.sparkrun_bin = str(
                _write_warning_sparkrun(
                    root / "fake-sparkrun-fail",
                    run_rc=1,
                    run_err="Error: cluster has no free capacity for a solo (1-node) run",
                )
            )
            bad = ws.validate_artifacts(recipe_rel_path=rel)
            self.assertEqual([e.code for e in bad.errors], ["render-failed"])
            self.assertIn("cluster has no free capacity", bad.errors[0].summary)
            self.assertNotIn("unauthenticated", bad.errors[0].summary)
            # The signature is what `last_error_sig` and retry-streak compare store.
            self.assertIn("cluster has no free capacity", bad.error_signature())

    def test_declared_mod_directory_validates_its_files(self) -> None:
        """A recipe mod is a directory (`mods/<name>`), not a single file."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-mod-dir",
                run_id="r-mod",
                sparkrun_bin=str(_write_fake_sparkrun(root / "fake-sparkrun", {"issues": []})),
            )
            ws.clone()
            rel = "recipes/qwen4/mod-arm.yaml"
            (ws.path / rel).write_text(
                "model: org/model-a\n"
                f"model_revision: {'a' * 40}\n"
                "runtime: sglang\n"
                'mods:\n  - "mods/patch"\n',
                encoding="utf-8",
            )
            patch = ws.path / "recipes/qwen4/mods/patch"
            patch.mkdir(parents=True)
            (patch / "run.sh").write_text("set -euo pipefail\ntrue\n", encoding="utf-8")

            ok = ws.validate_artifacts(
                recipe_rel_path=rel,
                expected_model_repo="org/model-a",
                mod_rel_paths=("recipes/qwen4/mods/patch",),
            )
            self.assertTrue(ok.ok, [e.summary for e in ok.errors])

            (patch / "broken.sh").write_text("if then fi\n", encoding="utf-8")
            broken = ws.validate_artifacts(
                recipe_rel_path=rel,
                expected_model_repo="org/model-a",
                mod_rel_paths=("recipes/qwen4/mods/patch",),
            )
            self.assertIn("bash-syntax-error", {e.code for e in broken.errors})

            empty = ws.path / "recipes/qwen4/mods/empty"
            empty.mkdir()
            hollow = ws.validate_artifacts(
                recipe_rel_path=rel,
                expected_model_repo="org/model-a",
                mod_rel_paths=("recipes/qwen4/mods/empty",),
            )
            self.assertIn("missing-mod-file", {e.code for e in hollow.errors})

            missing = ws.validate_artifacts(
                recipe_rel_path=rel,
                expected_model_repo="org/model-a",
                mod_rel_paths=("recipes/qwen4/mods/ghost",),
            )
            self.assertIn("missing-mod-file", {e.code for e in missing.errors})

    def test_open_or_update_pr_caches_github_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            fake_gh = _write_fake_gh_view(
                root / "fake-gh",
                {
                    "url": "https://github.com/example/repo/pull/9",
                    "title": "Merged title",
                    "state": "MERGED",
                    "mergedAt": "2026-12-06T00:49:33Z",
                    "closedAt": "2026-12-06T00:49:33Z",
                },
            )
            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-pr-state",
                run_id="r-pr-state",
                gh_bin=str(fake_gh),
            )
            ws.clone()
            pr = ws.open_or_update_pr(title="Local title", body="body", commit_sha="a" * 40)
            self.assertFalse(pr.created)
            self.assertEqual(pr.title, "Merged title")
            self.assertEqual(pr.state, "MERGED")
            self.assertEqual(pr.merged_at, "2026-12-06T00:49:33Z")

    def test_commit_allows_an_artifact_already_on_main(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, src = _init_bare_and_source(root)
            rel = "recipes/rag/already-here.yaml"
            (src / "recipes" / "rag").mkdir(parents=True)
            (src / rel).write_text("model: org/embed\n", encoding="utf-8")
            _git(src, "add", rel)
            _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "land embed arm")
            _git(src, "push", "origin", "main")

            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-embed",
                run_id="r-embed",
            )
            ws.clone()
            head = _git(ws.path, "rev-parse", "HEAD")
            sha = ws.commit_and_push(paths=[rel], message="Author embed arm", push=True)
            self.assertEqual(sha, head)
            self.assertEqual(_git(bare, "branch", "--list", ws.branch_name), "")

            # Negative control: a modified artifact outside the paths still fails.
            (ws.path / rel).write_text("model: org/embed-changed\n", encoding="utf-8")
            with self.assertRaises(WorkspaceError):
                ws.commit_and_push(paths=["README.md"], message="Author embed arm", push=False)

    def _move_main(self, root: Path, bare: Path, rel: str, text: str) -> str:
        """Land one commit on main from a second clone; returns the new tip."""
        other = root / "other"
        if not other.exists():
            _git(root, "clone", str(bare), str(other))
        target = other / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        _git(other, "add", rel)
        _git(other, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", f"land {rel}")
        _git(other, "push", "origin", "main")
        return _git(bare, "rev-parse", "refs/heads/main")

    def test_fresh_branch_starts_at_origin_main_not_the_source_head(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, src = _init_bare_and_source(root)
            main_tip = self._move_main(root, bare, "landed.txt", "landed\n")
            self.assertNotEqual(
                _git(src, "rev-parse", "HEAD"), main_tip, "the source checkout is behind"
            )

            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-fresh",
                run_id="r-fresh",
            )
            ws.clone()
            self.assertEqual(_git(ws.path, "rev-parse", "HEAD"), main_tip)
            self.assertTrue((ws.path / "landed.txt").is_file())

    def test_commit_and_push_rebases_onto_a_moved_main(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, src = _init_bare_and_source(root)
            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-moved",
                run_id="r-moved",
            )
            ws.clone()
            (ws.path / "mine.txt").write_text("mine\n", encoding="utf-8")
            main_tip = self._move_main(root, bare, "theirs.txt", "theirs\n")

            sha = ws.commit_and_push(
                paths=["mine.txt"], message="Add the mine fixture file", push=True
            )
            self.assertEqual(ws.base_sync, "synced")
            self.assertEqual(_git(bare, "rev-parse", f"refs/heads/{ws.branch_name}"), sha)
            # The pushed branch is the moved main plus exactly our commit.
            self.assertEqual(_git(ws.path, "rev-list", "--count", f"{main_tip}..HEAD"), "1")
            self.assertTrue((ws.path / "theirs.txt").is_file())

    def test_commit_and_push_refuses_a_conflicting_base_with_a_signature(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, src = _init_bare_and_source(root)
            ws = IsolatedWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-conflict",
                run_id="r-conflict",
            )
            ws.clone()
            (ws.path / "README.md").write_text("# Registry\n\nmine\n", encoding="utf-8")
            self._move_main(root, bare, "README.md", "# Registry\n\ntheirs\n")

            with self.assertRaises(WorkspaceError) as caught:
                ws.commit_and_push(
                    paths=["README.md"], message="Update the fixture readme"
                )
            self.assertIn("base_sync_conflict: README.md", str(caught.exception))
            # The rebase was aborted: the branch is back on our own commit and the
            # branch never reached the remote.
            self.assertEqual(_git(ws.path, "rev-parse", "--abbrev-ref", "HEAD"), ws.branch_name)
            self.assertEqual(_git(ws.path, "status", "--porcelain"), "")
            self.assertEqual(_git(bare, "branch", "--list", ws.branch_name), "")

    def test_base_sync_fetch_failure_falls_back(self) -> None:
        class _NoFetchWorkspace(IsolatedWorkspace):
            def _run_git(self, args, *, cwd=None, check=True):
                if args and args[0] == "fetch":
                    raise WorkspaceError("fetch unavailable")
                return super()._run_git(args, cwd=cwd, check=check)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, src = _init_bare_and_source(root)
            ws = _NoFetchWorkspace(
                source_repo=src,
                workspaces_root=root / "workspaces",
                item_id="item-nofetch",
                run_id="r-nofetch",
            )
            ws.clone()
            (ws.path / "fallback.txt").write_text("fallback\n", encoding="utf-8")
            sha = ws.commit_and_push(
                paths=["fallback.txt"], message="Add the fallback fixture", push=True
            )
            self.assertEqual(ws.base_sync, "skipped")
            self.assertEqual(_git(bare, "rev-parse", f"refs/heads/{ws.branch_name}"), sha)


if __name__ == "__main__":
    unittest.main()

"""Guards for tools/recipe-updates.py — the daily census CI and the factory run.

Run:
    uv run python -B -m unittest tests.test_recipe_updates

Stdlib only, no network: every registry call is served by a fixture, and a URL
without a fixture is an error, so a test can never quietly reach the internet.

Why this file exists.  A census that silently skips a check reports "clean" for
work it never did.  Each check therefore carries a drifting fixture (the check
must fire) and a clean fixture (it must not), the lint check adds its
version-change and unavailable controls, and the coverage assertions prove an
unavailable check can never read as clean.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "recipe-updates.py"
ISSUE_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "pin-drift-issue-1.md"

SHA_HEAD = "a" * 40
PIN = "b" * 40
NEW_DIGEST = "sha256:" + "c" * 64
OLD_DIGEST = "sha256:" + "d" * 64
NOW = "2026-12-09T00:00:00Z"


def _load_tool():
    spec = importlib.util.spec_from_file_location("recipe_updates", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules["recipe_updates"] = module
    spec.loader.exec_module(module)
    return module


tool = _load_tool()
sweep = tool.sweep


class FakeFetch:
    """Ordered `(url substring, response)` rules; an unmatched URL is a failure."""

    def __init__(self, rules):
        self.rules = list(rules)
        self.calls = []

    def __call__(self, url, headers, timeout):
        self.calls.append(url)
        for needle, value in self.rules:
            if needle in url:
                if isinstance(value, Exception):
                    raise value
                if callable(value):
                    return value(url, headers)
                return value
        raise sweep.FetchError(url, "no fixture for this URL", 599)


def upstream_commit(sha):
    return {"sha": sha, "commit": {"committer": {"date": "2026-10-22T00:00:00Z"}}}


def github_base(upstream_sha="e" * 40):
    return [
        ("api.github.com/repos/ggml-org/llama.cpp/commits?sha=master",
         (200, {}, json.dumps([upstream_commit(upstream_sha)]))),
        ("api.github.com/repos/ggml-org/llama.cpp/releases/latest",
         (200, {}, json.dumps({"tag_name": "v0.7.0"}))),
        (f"raw.githubusercontent.com/ggml-org/llama.cpp/{upstream_sha}/src/models/mellum.cpp",
         (200, {}, "// MTP: graph_mtp\n")),
        (f"raw.githubusercontent.com/ggml-org/llama.cpp/{upstream_sha}/src/models/kolibri1.cpp",
         (200, {}, "// kolibri1\n")),
        (f"raw.githubusercontent.com/ggml-org/llama.cpp/{upstream_sha}/src/models/"
         "vllm-decision2.cpp", (200, {}, "// vllm-decision2\n")),
        (f"raw.githubusercontent.com/ggml-org/llama.cpp/{upstream_sha}/ggml/src/ggml-cuda/"
         "CMakeLists.txt", (200, {}, "# CUDA\n121a-real\n")),
    ]


def hub_rules(namespace, name, tag, tag_digest, newest="newest-tag"):
    return [
        (f"hub.docker.com/v2/repositories/{namespace}/{name}/tags/{tag}",
         (200, {}, json.dumps({"name": tag, "digest": tag_digest,
                               "last_updated": "2026-10-21T00:00:00Z"}))),
        (f"hub.docker.com/v2/repositories/{namespace}/{name}/tags?",
         (200, {}, json.dumps({"results": [
             {"name": newest, "digest": NEW_DIGEST,
              "last_updated": "2026-10-21T00:00:00Z"}]}))),
    ]


def hf_rules(repo, head, diff="", model_id=None):
    return [
        (f"huggingface.co/api/models/{repo}?blobs=false",
         (200, {}, json.dumps({"sha": head, "id": model_id if model_id is not None else repo,
                               "tags": ["text-generation"],
                               "lastModified": "2026-10-20T00:00:00Z"}))),
        (f"huggingface.co/api/models/{repo}/compare/",
         (200, {}, diff)),
    ]


def model_rules(repo, head, pin, weights=True):
    diff = ("diff --git a/model-00001.safetensors b/model-00001.safetensors\n"
            if weights else "diff --git a/README.md b/README.md\n")
    return hf_rules(repo, head, diff) if head != pin else hf_rules(repo, head)


RECIPE = """\
runtime: sglang
model: acme/thing-NVFP4
model_revision: {pin}
container: {container}
command: >
  serve {model}
"""


def recipe_text(container=f"ns/img:v1@{OLD_DIGEST}", pin=PIN):
    return RECIPE.format(pin=pin, container=container, model="${MODEL}")


def write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def git_repo(root: Path, files: dict[str, str]) -> None:
    write_tree(root, files)
    for argv in (["git", "init", "-q"], ["git", "add", "-A"],
                 ["git", "-c", "user.email=g@example.invalid", "-c", "user.name=guard",
                  "commit", "-qm", "fixture"]):
        subprocess.run(argv, cwd=root, check=True, capture_output=True)


def run_tool(root: Path, rules, extra=(), **kwargs):
    fake = FakeFetch(rules)
    argv = ["--repo", str(root), "--now", NOW, *extra]
    with contextlib.redirect_stdout(io.StringIO()):
        return tool.run(argv, fetch=fake, **kwargs)


def clean_rules(model_head=PIN, container_digest=OLD_DIGEST):
    return github_base() + hub_rules("ns", "img", "v1", container_digest) + model_rules(
        "acme/thing-NVFP4", model_head, PIN) + [
        ("huggingface.co/api/models?filter=base_model:quantized:", (200, {}, "[]"))]


class CheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_a_newer_release_is_report_only_and_floating_gates(self):
        git_repo(self.root, {"recipes/x/arm.yaml": recipe_text()})
        # A moved release digest is report-only: no finding, no exit-1 gate.
        code, report = run_tool(self.root, clean_rules(container_digest=NEW_DIGEST), ["--only", "A"])
        self.assertEqual((code, report["findings"]), (0, []))

        # Negative control: a tag without a digest is a defect and still gates.
        git_repo(self.root, {"recipes/x/arm.yaml": recipe_text(container="ns/img:v1")})
        code, report = run_tool(self.root, clean_rules(), ["--only", "A"])
        self.assertEqual(code, 1)
        found = [f for f in report["findings"] if f["check"] == "A"]
        self.assertEqual([f["check_class"] for f in found], ["A:container-floating"])
        self.assertEqual(found[0]["severity"], "normal")

        git_repo(self.root, {"recipes/x/arm.yaml": recipe_text()})
        code, report = run_tool(self.root, clean_rules(), ["--only", "A"])
        self.assertEqual((code, report["findings"]), (0, []))
        self.assertEqual(report["coverage"]["A"]["state"], "ran")

    def test_b_model_drift_fires_only_on_weight_changes(self):
        git_repo(self.root, {"recipes/x/arm.yaml": recipe_text()})
        code, report = run_tool(self.root, clean_rules(model_head=SHA_HEAD), ["--only", "B"])
        self.assertEqual(code, 1)
        self.assertEqual(report["findings"][0]["check_class"], "B:model-stale-weights")
        self.assertEqual(report["findings"][0]["severity"], "high")

        docs = github_base() + hub_rules("ns", "img", "v1", OLD_DIGEST) + model_rules(
            "acme/thing-NVFP4", SHA_HEAD, PIN, weights=False)
        # A docs-only model change is report-only: no finding, no gate.
        code, report = run_tool(self.root, docs, ["--only", "B"])
        self.assertEqual((code, report["findings"]), (0, []))

        code, report = run_tool(self.root, clean_rules(), ["--only", "B"])
        self.assertEqual((code, report["findings"]), (0, []))

    def test_c_build_ref_drift_fires_and_clean_control(self):
        git_repo(self.root, {"recipes/x/arm.yaml": recipe_text(),
                             "Dockerfile.arm": "ARG FORK_REPO=https://github.com/me/fork.git\n"
                                               "ARG FORK_REF=" + PIN + "\n"})
        behind = github_base() + [
            ("api.github.com/repos/me/fork/commits/" + PIN + "/branches-where-head",
             (200, {}, json.dumps([{"name": "main"}]))),
            ("api.github.com/repos/me/fork/compare/" + PIN + "...main",
             (200, {}, json.dumps({"behind_by": 0, "ahead_by": 0}))),
            ("api.github.com/repos/me/fork/compare/ggml-org:master..." + PIN,
             (200, {}, json.dumps({"behind_by": 0, "ahead_by": 0}))),
        ] + hub_rules("ns", "img", "v1", OLD_DIGEST) + model_rules("acme/thing-NVFP4", PIN, PIN)
        code, report = run_tool(self.root, behind, ["--only", "C"])
        self.assertEqual((code, report["findings"]), (0, []))

        ahead = [rule for rule in behind if "compare/" + PIN + "...main" not in rule[0]]
        ahead.insert(1, ("api.github.com/repos/me/fork/compare/" + PIN + "...main",
                         (200, {}, json.dumps({"behind_by": 3, "ahead_by": 0}))))
        code, report = run_tool(self.root, ahead, ["--only", "C"])
        self.assertEqual(code, 1)
        self.assertIn("C:build-input-stale",
                      [f["check_class"] for f in report["findings"]])

    def test_c_llama_upstream_gap_is_a_low_severity_signal(self):
        git_repo(self.root, {"recipes/x/arm.yaml": recipe_text(),
                             "Dockerfile.arm": "ARG LLAMA_REPO=https://github.com/me/llama-fork.git\n"
                                               "ARG LLAMA_REF=" + PIN + "\n"})
        rules = github_base() + [
            ("api.github.com/repos/me/llama-fork/commits/" + PIN + "/branches-where-head",
             (200, {}, json.dumps([{"name": "main"}]))),
            ("api.github.com/repos/me/llama-fork/compare/" + PIN + "...main",
             (200, {}, json.dumps({"behind_by": 0, "ahead_by": 0}))),
            ("api.github.com/repos/me/llama-fork/compare/ggml-org:master..." + PIN,
             (200, {}, json.dumps({"behind_by": 5, "ahead_by": 2}))),
        ] + hub_rules("ns", "img", "v1", OLD_DIGEST) + model_rules("acme/thing-NVFP4", PIN, PIN)
        code, report = run_tool(self.root, rules, ["--only", "C"])
        gap = [f for f in report["findings"] if f["check_class"] == "C:llama-upstream-gap"]
        self.assertEqual(len(gap), 1)
        self.assertEqual(gap[0]["severity"], "low")

    def _receipts_db(self, created="2026-08-01T00:00:00Z"):
        db = self.root / "factory.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE receipts (recipe_path TEXT, created_at TEXT, measured INT)")
        conn.execute("INSERT INTO receipts VALUES (?, ?, 1)", ("recipes/x/arm.yaml", created))
        conn.commit()
        conn.close()
        return db

    def test_d_newer_quantisation_fires_and_clean_control(self):
        git_repo(self.root, {"recipes/x/arm.yaml": recipe_text()})
        db = self._receipts_db()
        found = github_base() + hub_rules("ns", "img", "v1", OLD_DIGEST) + model_rules(
            "acme/thing-NVFP4", PIN, PIN) + [(
            "huggingface.co/api/models?filter=base_model:quantized:acme/thing-NVFP4",
            (200, {}, json.dumps([
                {"id": "acme/thing-NVFP4-awq", "tags": ["awq", "4-bit"],
                 "lastModified": "2026-11-01T00:00:00Z"},
                {"id": "nvidia/thing-NVFP4-fp8", "tags": ["fp8"],
                 "lastModified": "2026-11-02T00:00:00Z"},
                {"id": "acme/thing-NVFP4", "tags": ["nvfp4"],
                 "lastModified": "2026-11-03T00:00:00Z"},
            ])))]
        code, report = run_tool(self.root, found, ["--only", "D", "--receipts", str(db)])
        self.assertEqual(code, 1)
        quants = {f["evidence"]["observed"]: f["severity"] for f in report["findings"]}
        self.assertEqual(quants, {"acme/thing-NVFP4-awq": "low",
                                  "nvidia/thing-NVFP4-fp8": "normal"})
        for finding in report["findings"]:
            self.assertIn(finding["evidence"]["observed"], finding["reason"])

        clean = github_base() + hub_rules("ns", "img", "v1", OLD_DIGEST) + model_rules(
            "acme/thing-NVFP4", PIN, PIN) + [(
            "huggingface.co/api/models?filter=base_model:quantized:acme/thing-NVFP4",
            (200, {}, json.dumps([
                {"id": "acme/thing-NVFP4", "tags": ["nvfp4"],
                 "lastModified": "2026-11-03T00:00:00Z"}])))]
        code, report = run_tool(self.root, clean, ["--only", "D", "--receipts", str(db)])
        self.assertEqual((code, report["findings"]), (0, []))

    def test_d_queries_the_served_flare_repo_not_the_cache_leaf(self):
        flare = recipe_text().replace("runtime: sglang", "runtime: flare-glp") + (
            "flare_glp:\n"
            "  source:\n"
            "    repository: acme/flare-core\n"
            f"    revision: {PIN}\n"
        )
        git_repo(self.root, {"recipes/x/arm.yaml": flare})
        db = self._receipts_db()
        rules = github_base() + hub_rules("ns", "img", "v1", OLD_DIGEST) + [(
            "huggingface.co/api/models?filter=base_model:quantized:acme/flare-core",
            (200, {}, json.dumps([
                {"id": "nvidia/flare-core-fp8", "tags": ["fp8"],
                 "lastModified": "2026-11-02T00:00:00Z"}])))]
        code, report = run_tool(self.root, rules, ["--only", "D", "--receipts", str(db)])
        self.assertEqual(code, 1)
        self.assertEqual(len(report["findings"]), 1)
        finding = report["findings"][0]
        self.assertEqual(finding["evidence"]["pinned"], "acme/flare-core")
        self.assertEqual(finding["evidence"]["observed"], "nvidia/flare-core-fp8")
        self.assertEqual(report["coverage"]["D"]["state"], "ran")
        self.assertNotIn("failed", report["coverage"]["D"]["detail"])

    def test_e_canonical_id_mismatch_fires_and_clean_control(self) -> None:
        git_repo(self.root, {"recipes/x/arm.yaml": recipe_text()})
        renamed = github_base() + hub_rules("ns", "img", "v1", OLD_DIGEST) + hf_rules(
            "acme/thing-NVFP4", PIN, "", model_id="acme/thing-NVFP4-refresh")
        code, report = run_tool(self.root, renamed, ["--only", "E"])
        self.assertEqual(code, 1)
        self.assertEqual(report["findings"][0]["check_class"], "E:hf-canonical-id")

        code, report = run_tool(self.root, clean_rules(), ["--only", "E"])
        self.assertEqual((code, report["findings"]), (0, []))

    def test_e_archived_github_repo_fires(self):
        git_repo(self.root, {"recipes/x/arm.yaml": recipe_text(),
                             "Dockerfile.arm": "ARG TOOL_REPO=https://github.com/me/tool.git\n"
                                               "ARG TOOL_REF=" + PIN + "\n"})
        rules = github_base() + [
            ("api.github.com/repos/me/tool/commits/" + PIN + "/branches-where-head",
             (200, {}, json.dumps([{"name": "main"}]))),
            ("api.github.com/repos/me/tool/compare/" + PIN + "...main",
             (200, {}, json.dumps({"behind_by": 0, "ahead_by": 0}))),
            ("api.github.com/repos/me/tool/compare/ggml-org:master..." + PIN,
             (200, {}, json.dumps({"behind_by": 0, "ahead_by": 0}))),
            ("api.github.com/repos/me/tool", (200, {}, json.dumps(
                {"archived": True, "full_name": "me/tool"}))),
        ] + hub_rules("ns", "img", "v1", OLD_DIGEST) + model_rules("acme/thing-NVFP4", PIN, PIN)
        code, report = run_tool(self.root, rules, ["--only", "E"])
        self.assertEqual(code, 1)
        self.assertEqual(report["findings"][0]["check_class"], "E:github-archived")

    def test_f_lint_drift_fires_and_version_change_control(self):
        git_repo(self.root, {"recipes/x/arm.yaml": recipe_text()})
        accept = self.root / "accepted.json"
        accept.write_text(json.dumps({"accepted": [], "lint_baseline": {
            "sparkrun_version": "0.4.3", "findings": []}}))

        def lint(_bin, _home, _root, rel, _timeout):
            return 1, json.dumps({"issues": [{"severity": "warning", "code": "unmapped-config-key",
                                              "summary": "x", "line": 3}]}), ""

        code, report = run_tool(self.root, clean_rules(), [
            "--only", "F", "--accept-file", str(accept)], sparkrun=lint,
            sparkrun_version="0.4.3")
        self.assertEqual(code, 1)
        self.assertEqual(report["findings"][0]["check_class"], "F:unmapped-config-key")

        def clean_lint(_bin, _home, _root, _rel, _timeout):
            return 0, json.dumps({"issues": []}), ""

        code, report = run_tool(self.root, clean_rules(), [
            "--only", "F", "--accept-file", str(accept)], sparkrun=clean_lint,
            sparkrun_version="0.4.3")
        self.assertEqual((code, report["findings"]), (0, []))

        # A sparkrun upgrade re-baselines: the same findings emit nothing.
        code, report = run_tool(self.root, clean_rules(), [
            "--only", "F", "--accept-file", str(accept)], sparkrun=lint,
            sparkrun_version="0.5.0")
        self.assertEqual((code, report["findings"]), (0, []))
        self.assertIn("re-baselined", report["coverage"]["F"]["detail"])

    def test_f_unavailable_is_never_clean(self):
        git_repo(self.root, {"recipes/x/arm.yaml": recipe_text()})
        accept = self.root / "accepted.json"
        accept.write_text(json.dumps({"accepted": [], "lint_baseline": {
            "sparkrun_version": "0.4.3", "findings": []}}))

        def broken(_bin, _home, _root, _rel, _timeout):
            return 2, "", "sparkrun: no such recipe"

        code, report = run_tool(self.root, clean_rules(), [
            "--only", "F", "--accept-file", str(accept)], sparkrun=broken,
            sparkrun_version="0.4.3")
        self.assertEqual(code, 2)
        self.assertFalse(report["clean"])
        self.assertEqual(report["coverage"]["F"]["state"], "unavailable")
        self.assertEqual(report["harms"]["unavailable"], ["F"])

    def test_g_stale_receipt_needs_a_newer_signal(self):
        git_repo(self.root, {"recipes/x/arm.yaml": recipe_text()})
        db = self.root / "factory.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE receipts (recipe_path TEXT, created_at TEXT, measured INT)")
        conn.execute("INSERT INTO receipts VALUES (?, '2026-09-01T00:00:00Z', 1)",
                     ("recipes/x/arm.yaml",))
        conn.execute("INSERT INTO receipts VALUES (?, '2026-12-08T00:00:00Z', 1)",
                     ("recipes/x/fresh.yaml",))
        conn.commit()
        conn.close()
        # The model drifted on 2026-10-20, after the receipt.
        code, report = run_tool(self.root, clean_rules(model_head=SHA_HEAD),
                                ["--only", "G", "--receipts", str(db)])
        self.assertEqual(code, 1)
        self.assertEqual(report["findings"][0]["check_class"], "G:measured-stale")
        self.assertGreater(report["findings"][0]["evidence"]["receipt_age_days"], 30)

        # Same receipts, no upstream signal: informational only, never a finding.
        code, report = run_tool(self.root, clean_rules(), ["--only", "G", "--receipts", str(db)])
        self.assertEqual((code, report["findings"]), (0, []))

    def test_g_without_receipts_is_skipped_not_clean_claimed(self):
        git_repo(self.root, {"recipes/x/arm.yaml": recipe_text()})
        code, report = run_tool(self.root, clean_rules(), ["--only", "G"])
        self.assertEqual(code, 0)
        self.assertEqual(report["coverage"]["G"]["state"], "skipped")


class ReportTests(unittest.TestCase):
    @staticmethod
    def _lint_clean(*_args):
        return 0, json.dumps({"issues": []}), ""

    def test_the_census_carries_the_declared_cves_without_a_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git_repo(
                root,
                {
                    "recipes/x/arm.yaml": recipe_text(container="ns/img:v1")
                    + "metadata:\n  security:\n    cves:\n      - CVE-2024-1111\n"
                },
            )
            # No security URL has a fixture: check H must never fetch.
            code, report = run_tool(
                root, clean_rules(), ["--only", "A,H"]
            )
        self.assertEqual(code, 1)
        self.assertEqual(report["findings"][0]["security"], {"cves": ["CVE-2024-1111"]})
        self.assertEqual(report["coverage"]["H"]["state"], "ran")

    def test_every_check_carries_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git_repo(root, {"recipes/x/arm.yaml": recipe_text()})
            code, report = run_tool(root, clean_rules(), sparkrun=self._lint_clean,
                                    sparkrun_version="0.4.3")
        self.assertEqual(code, 0)
        self.assertEqual(sorted(report["coverage"]), list(tool.CHECKS))
        self.assertTrue(all(row["state"] in ("ran", "unavailable", "skipped")
                            for row in report["coverage"].values()))

    def test_dedupe_keeps_the_stronger_severity(self):
        rows = [
            tool._finding("A", "A:x", "recipes/a.yaml", "pin", "low", observed="1"),
            tool._finding("A", "A:x", "recipes/a.yaml", "pin", "high", observed="1"),
        ]
        self.assertEqual(len(tool.dedupe_findings(rows)), 1)
        self.assertEqual(tool.dedupe_findings(rows)[0]["severity"], "high")

    def test_markdown_names_coverage_and_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git_repo(root, {"recipes/x/arm.yaml": recipe_text(container="ns/img:v1")})
            _code, report = run_tool(root, clean_rules(), ["--only", "A"])
        text = tool.render_markdown(report)
        self.assertIn("| A | ran |", text)
        self.assertIn("| normal | A |", text)


class PinDriftIssueTests(unittest.TestCase):
    """The census consumes the CI pin-drift issue instead of re-running the sweep."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        git_repo(self.root, {"recipes/x/arm.yaml": recipe_text()})

    def _run_issue(self, text: str, extra=()):
        issue = self.root / "issue.md"
        issue.write_text(text, encoding="utf-8")
        # No fetch rules: any live sweep network call would fail the test.
        return run_tool(self.root, [], ["--pin-drift-issue", str(issue), *extra])

    def test_the_issue_drives_a_b_c_without_a_live_sweep(self):
        code, report = self._run_issue(ISSUE_FIXTURE.read_text(), ["--only", "A,B,C"])
        self.assertEqual(code, 1)
        classes = sorted(f["check_class"] for f in report["findings"])
        self.assertEqual(classes, [
            "A:container-floating",
            "B:model-stale-weights",
            "C:build-input-floating",
            "C:llama-upstream-gap",
        ])
        by_class = {f["check_class"]: f for f in report["findings"]}
        model = by_class["B:model-stale-weights"]
        self.assertEqual(model["severity"], "high")
        self.assertEqual(model["evidence"]["as_of"], "2026-12-16T17:17:47Z")
        self.assertEqual(model["proposed_change"], {
            "field": "model",
            "from": "63bd878fce33430104b558ccff51f36b01b9a807",
            "to": "02f9b7fa115254c520bf03f086b1dc5619b69243",
        })
        self.assertEqual(by_class["A:container-floating"]["proposed_change"], {})
        self.assertEqual(by_class["C:build-input-floating"]["proposed_change"], {})
        gap = by_class["C:llama-upstream-gap"]
        self.assertEqual(gap["recipe_path"], "recipes/decision/Dockerfile.llama-cpp-decision2")
        self.assertEqual(gap["evidence"]["observed"], "1878")
        for check in ("A", "B", "C"):
            self.assertEqual(report["coverage"][check]["state"], "ran")
        self.assertEqual(report["sweep_totals"]["recipes"], 121)

    def test_an_accepted_hold_suppresses_its_finding_and_a_clean_issue_parses(self):
        text = """\
Sweep exit code: `0` (0 clean, 1 drift, 2 could not run)

# Pin refresh sweep — 2026-12-16T17:17:47Z

121 recipes, 131 model pins, 121 container pins, 41 build inputs; **0 drift row(s)**, 1 accepted hold(s), 0 report-only row(s), exit 0.

No drift class present.

## Accepted holds (reported, not gating)

| class | arm | field | pinned | since | reason |
|---|---|---|---|---|---|
| `model-stale-weights` | `recipes/qwen4/qwen4-35b-a3b-mxfp4-fp8attn-solo-vllm.yaml` | `model` | `63bd878fce33430104b558ccff51f36b01b9a807` | 2026-10-22 | deliberate freeze |

## llama.cpp

| need | upstream supports | evidence |
|---|---|---|
| `graph_mtp` | **yes** | found |
"""
        code, report = self._run_issue(text, ["--only", "A,B,C"])
        self.assertEqual((code, report["findings"]), (0, []))
        self.assertEqual(report["suppressed"], [{
            "check": "B",
            "check_class": "model-stale-weights",
            "recipe_path": "recipes/qwen4/qwen4-35b-a3b-mxfp4-fp8attn-solo-vllm.yaml",
            "reason": "deliberate freeze",
            "since": "2026-10-22",
        }])
        for check in ("A", "B", "C"):
            self.assertEqual(report["coverage"][check]["state"], "ran")

    def test_a_clean_report_issue_parses_to_no_findings(self):
        text = """\
Sweep exit code: `0` (0 clean, 1 drift, 2 could not run)

# Pin refresh sweep — 2026-12-16T17:17:47Z

121 recipes, 131 model pins, 121 container pins, 41 build inputs; **0 drift row(s)**, 0 accepted hold(s), 1 report-only row(s), exit 0.

No drift class present.

## Report-only (no re-pin proposal, no gate)

| class | arm | field | pinned | observed | reason |
|---|---|---|---|---|---|
| `model-stale-docs` | `recipes/cybersec/nex-n2.5-mini-uncensored-nvfp4-sglang.yaml` | `model` | `a882e5378e2dbde18ab6a17c4e9082ee476550fa` | `58518dfda388427c48f8f5732abfe38c97aa108e` | only non-weight files changed since the pin: README.md |

## llama.cpp

| need | upstream supports | evidence |
|---|---|---|
| `graph_mtp` | **yes** | found |
"""
        code, report = self._run_issue(text, ["--only", "A,B,C"])
        self.assertEqual((code, report["findings"], report["suppressed"]), (0, [], []))
        self.assertEqual(report["sweep_totals"]["report_only"], 1)
        for check in ("A", "B", "C"):
            self.assertEqual(report["coverage"][check]["state"], "ran")

    def test_malformed_issue_bodies_fail_closed(self):
        text = ISSUE_FIXTURE.read_text()
        lines = text.splitlines()
        cases = {
            "missing exit marker": "\n".join(lines[1:]),
            "sweep could not run": text.replace("Sweep exit code: `1`",
                                                "Sweep exit code: `2`", 1),
            "missing sweep header": text.replace(
                "# Pin refresh sweep — 2026-12-16T17:17:47Z\n", "", 1),
            "missing summary": "\n".join(
                line for line in lines if not line.startswith("121 recipes,")),
            "drift count mismatch": text.replace(
                "**3 drift row(s)**", "**4 drift row(s)**", 1),
            "unknown class": text.replace(
                "`model-stale-weights`", "`model-weird`", 1),
            "missing llama section": text.split("## llama.cpp")[0],
            "invalid behind_by": text.replace("| pin-current | 1878 |",
                                              "| pin-current | soon |", 1),
            "exit 1 with no rows": (
                "Sweep exit code: `1` (0 clean, 1 drift, 2 could not run)\n\n"
                "# Pin refresh sweep — 2026-12-16T17:17:47Z\n\n"
                "1 recipes, 1 model pins, 1 container pins, 1 build inputs; "
                "**0 drift row(s)**, 0 accepted hold(s), 0 report-only row(s), exit 1.\n\n"
                "No drift class present.\n\n## llama.cpp\n\n"
                "| need | upstream supports | evidence |\n|---|---|---|\n"
            ),
        }
        for name, body in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(tool.sweep.SweepError):
                    tool.parse_pin_drift_issue(body)

    def test_an_unreadable_issue_file_exits_two(self):
        missing = self.root / "absent.md"
        with contextlib.redirect_stderr(io.StringIO()):
            code = tool.main(["--repo", str(self.root), "--only", "A,B,C",
                              "--pin-drift-issue", str(missing)])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()

"""Guards over `.github/`: the four workflows exist, parse as workflow-shaped YAML text, and keep
the promises their comments make (x86-only gate, no silently-green job, no cluster identifiers).

The repo is stdlib-only by design and carries no PyYAML, so this parses the workflow files as
TEXT: top-level keys at column 0, job ids at two spaces under `jobs:` (or one space under
`jobs:`), steps as `      - ` blocks. A missing or empty structure RAISES; it never passes
vacuously. Every guard has a negative control that mutates text in memory.
"""
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
GATE = WORKFLOWS / "gate.yml"
SWEEP = WORKFLOWS / "refresh-sweep.yml"
LLAMA = WORKFLOWS / "llamacpp-engine.yml"
PR_BODY = WORKFLOWS / "pr-body.yml"
REPORT_SCRIPT = REPO_ROOT / ".github" / "scripts" / "llamacpp-engine-report.py"
MARKER_SCRIPT = REPO_ROOT / ".github" / "scripts" / "sweep-marker.py"

# Cluster/DGX identifiers that must never reach a workflow: the registry ships to third parties.
IDENTIFIERS = (r"littlecedar\.net", r"\bspark-head\b", r"\b10\.0\.4\.\d", r"\bwopr\b", r"\bWOPR_")


def _text(path):
    if not path.is_file():
        raise AssertionError(f"missing workflow: {path.relative_to(REPO_ROOT)}")
    return path.read_text(encoding="utf-8")


def top_level_keys(text):
    """Column-0 `key:` names; empty RAISES (a file with no top-level keys is not a workflow)."""
    keys = [m.group(1) for m in re.finditer(r"(?m)^([A-Za-z_][A-Za-z0-9_-]*):", text)]
    if not keys:
        raise AssertionError("no top-level keys found")
    return keys


def pull_request_types(text):
    """The `types:` list under `on.pull_request`; [] when the trigger declares none."""
    trigger = re.search(r"(?m)^  pull_request:[ \t]*\n((?:    .*\n?)*)", text)
    if trigger is None:
        return []
    entry = re.search(r"(?m)^    types:[ \t]*\[(.*)\][ \t]*$", trigger.group(1))
    if entry is None:
        return []
    return [part.strip().strip("'\"") for part in entry.group(1).split(",") if part.strip()]


def pr_body_concurrency_findings(text):
    """Reasons a rapid edit series would pile up runs instead of superseding them."""
    findings = []
    if "cancel-in-progress: true" not in text:
        findings.append("no cancel-in-progress: true")
    if "group: pr-body-${{ github.event.pull_request.number }}" not in text:
        findings.append("no per-PR concurrency group")
    return findings


def job_ids(text):
    """Job ids under `jobs:`; a `jobs:` block with no job RAISES."""
    lines = text.splitlines()
    if "jobs:" not in lines:
        raise AssertionError("no top-level `jobs:` line")
    ids, seen = [], False
    for line in lines[lines.index("jobs:") + 1:]:
        if line and not line.startswith(" "):
            break                       # next top-level key: the jobs block ended
        m = re.fullmatch(r" {1,2}([A-Za-z0-9_-]+):", line)
        if m:
            ids.append(m.group(1))
            seen = True
    if not seen:
        raise AssertionError("`jobs:` with no job ids")
    return ids


def step_blocks(text):
    """Each `      - ` step as one string; no step at all RAISES."""
    blocks, cur = [], None
    for line in text.splitlines():
        if line.startswith("      - "):
            if cur is not None:
                blocks.append("\n".join(cur))
            cur = [line]
        elif cur is not None:
            cur.append(line)
    if cur is not None:
        blocks.append("\n".join(cur))
    if not blocks:
        raise AssertionError("no `      - ` step blocks found")
    return blocks


def identifier_findings(text):
    return [p for p in IDENTIFIERS if re.search(p, text, re.IGNORECASE)]


def unguarded_apply_steps(text):
    """Steps that pass `--apply` without the apply guard in the same block."""
    return [b.splitlines()[0] for b in step_blocks(text)
            if "--apply" in b and "env.APPLY == 'true'" not in b]


def uv_tolerance_findings(text):
    """`setup-uv`'s own download failing (504) must not red the run: it is tolerated, `uv sync` is
    gated on it, and every consumer of `uv` has a `python3` path (measured 2026-11-08, runs
    1111/1120 went red on the action before any check ran)."""
    findings = []
    uv = [b for b in step_blocks(text) if "astral-sh/setup-uv@" in b]
    if not uv:
        findings.append("no setup-uv step")
    elif "id: uv" not in uv[0] or "continue-on-error: true" not in uv[0]:
        findings.append("setup-uv is required, not tolerated")
    sync = [b for b in step_blocks(text) if "uv sync --frozen" in b]
    if not sync or "steps.uv.outcome == 'success'" not in sync[0]:
        findings.append("uv sync is not gated on the uv step")
    if text.count('PY="python3"') < 2:
        findings.append("a py_compile step assumes uv")
    return findings


def job_env_lines(text):
    """Values of every job-level `env:` block. `runner` is NOT a legal context there — using it
    makes the workflow fail to compile before any job starts (measured: seven runs, zero jobs)."""
    lines, inside = [], False
    for line in text.splitlines():
        if re.fullmatch(r"    env:", line):
            inside = True
            continue
        if inside and re.match(r"      \S", line):
            lines.append(line)
            continue
        if inside and line.strip() and not line.startswith("      "):
            inside = False
    return lines        # [] means the workflow has no job-level env at all


def nonzero_exit_blocks(text):
    """Steps that can end the job non-zero, except the two sanctioned shapes: the opt-in
    `FAIL_ON_DRIFT` step and the impossible-branch `unexpected exit code` guard."""
    out = []
    for b in step_blocks(text):
        if "exit 1" not in b:
            continue
        if "env.FAIL_ON_DRIFT == 'true'" in b or "unexpected exit code" in b:
            continue
        out.append(b.splitlines()[0])
    return out


def push_findings(text):
    """The built image goes to GHCR on the run's own token: a `packages: write`-less job fails 403
    after the arm64 build, and a Docker Hub credential path needs a secret nobody has to store."""
    build = text[text.index("  build:"):]
    findings = []
    if "ghcr.io/littlecedar/dgx-spark-llama-cpp:upstream-$SHORT" not in build:
        findings.append("build job does not tag ghcr.io/littlecedar/dgx-spark-llama-cpp")
    if not re.search(r"(?m)^  packages: write", text[text.index("\npermissions:"):text.index("jobs:")]):
        findings.append("no workflow-level `packages: write`")
    if 'docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin' not in build:
        findings.append("no GHCR login as the run's actor")
    if "GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}" not in build:
        findings.append("the login does not draw on secrets.GITHUB_TOKEN")
    if "DOCKERHUB" in text.upper():
        findings.append("a Docker Hub credential reference remains")
    return findings


def disk_floor_findings(text, floor_gb=20):
    """The build job must prune a hosted runner's disk, print it, and refuse to start under the
    floor instead of letting `docker build` die mid-link. Returns what is missing."""
    blocks = [b for b in step_blocks(text) if "df -h /" in b]
    if not blocks:
        return ["no step prints `df -h /`"]
    block = blocks[0]
    findings = [f"does not prune {path}" for path in
                ("/usr/share/dotnet", "/usr/lib/android-sdk", "/usr/local/lib/android",
                 "/opt/ghc", "/opt/hostedtoolcache") if path not in block]
    if f"-lt {floor_gb}" not in block:
        findings.append(f"no `-lt {floor_gb}` free-space refusal")
    if "::error::" not in block or "exit 1" not in block:
        findings.append("no `::error::` + `exit 1` failure")
    return findings


def hosted_runner_findings(text):
    """The build job must run on GitHub's hosted arm64 runner for both triggers — a manual dispatch
    and a push that changes a build input: no repository-variable gate and no self-hosted label
    array whose runner is never registered."""
    build = text[text.index("  build:"):]
    findings = []
    if "runs-on: ubuntu-24.04-arm" not in build:
        findings.append("build job does not name `runs-on: ubuntu-24.04-arm`")
    if "vars.ARM64_RUNNER_ENABLED" in text:
        findings.append("build job is still gated on a repository variable")
    if "self-hosted" in text:
        findings.append("a self-hosted label array or register-a-runner claim remains")
    if any(f"github.event_name == '{event}'" not in build
           for event in ("workflow_dispatch", "push")):
        findings.append("build job does not run on both workflow_dispatch and a build-input push")
    return findings


def build_trigger_findings(text):
    """The push trigger must watch every build input on a factory branch: a Dockerfile edit that
    does not rebuild leaves a tag serving the previous base. `main` must stay out of it — a
    merge-time rebuild would move a tag whose digest the recipes already pin."""
    top = text[text.index("\non:"):text.index("\npermissions:")]
    findings = []
    if "  push:" not in top:
        findings.append("no `push:` trigger for a build-input change")
    for path in ("recipes/explore/Dockerfile.llamacpp-upstream",
                 "recipes/explore/Dockerfile.kolibri1-llamacpp",
                 "recipes/decision/Dockerfile.llama-cpp-decision2",
                 ".github/workflows/llamacpp-engine.yml"):
        if path not in top:
            findings.append(f"push trigger does not watch {path}")
    if '- "autofactory/**"' not in top:
        findings.append("push trigger does not cover the factory branches")
    if "- main" in top:
        findings.append("push trigger includes `main`: a merge would republish a pinned tag")
    return findings


def matrix_legs(text):
    """The build job's `matrix.include` legs as dicts; a missing or empty matrix RAISES.

    Parsed as text like the rest of this module: the job's `steps:` line bounds the matrix block,
    and every leg starts at the ten-space `- ` after `include:`. A leg missing `tag`,
    `dockerfile` or `ref` RAISES rather than passing with a partial dict.
    """
    if "  build:" not in text:
        raise AssertionError("no `build:` job")
    build = text[text.index("  build:"):]
    try:
        matrix = build[build.index("      matrix:"):build.index("    steps:")]
    except ValueError as exc:
        raise AssertionError("build job has no matrix before `steps:`") from exc
    legs = []
    for block in re.split(r"(?m)^          - ", matrix)[1:]:
        leg = {}
        for key in ("tag", "dockerfile", "ref"):
            match = re.search(rf"(?m)^(?:            )?{key}: (.+)$", block)
            if match is None:
                raise AssertionError(f"matrix leg without `{key}`")
            leg[key] = match.group(1).strip().strip('"')
        legs.append(leg)
    if not legs:
        raise AssertionError("build matrix has no legs")
    return legs


def fork_ref_drift_findings(text):
    """Each fork leg's literal ref must equal its Dockerfile's `ARG LLAMA_REF` default(s).

    A fork tag names its commit (`kolibri1-0.4.0-68fa28b-cu135`); editing the Dockerfile default
    without the matrix ref, or the matrix ref without the default, would publish an image whose
    tag is a lie. The upstream leg is exempt: its ref comes from the dispatch input.
    """
    findings = []
    for leg in matrix_legs(text):
        if not leg["tag"]:
            continue
        dockerfile = REPO_ROOT / leg["dockerfile"]
        if not dockerfile.is_file():
            findings.append(f"{leg['dockerfile']}: no such Dockerfile")
            continue
        defaults = set(re.findall(
            r"(?m)^ARG LLAMA_REF=(\S*)$", dockerfile.read_text(encoding="utf-8")))
        if defaults != {leg["ref"]}:
            findings.append(
                f"{leg['dockerfile']}: ARG LLAMA_REF defaults {sorted(defaults)} "
                f"!= matrix ref {leg['ref']}")
    return findings


class WorkflowFiles(unittest.TestCase):
    def test_the_four_workflows_exist(self):
        for path in (GATE, SWEEP, LLAMA, PR_BODY):
            self.assertTrue(path.is_file(), f"missing {path.relative_to(REPO_ROOT)}")

    def test_only_the_four_workflow_files_exist(self):
        # A conflict copy (`*.sync-conflict-*.yml`) in this directory would be loaded by
        # GitHub as a fourth workflow — a second nightly sweep — so the listing is exact.
        self.assertEqual(sorted(p.name for p in WORKFLOWS.iterdir()),
                         ["gate.yml", "llamacpp-engine.yml", "pr-body.yml", "refresh-sweep.yml"])

    def test_each_is_workflow_shaped(self):
        for path in (GATE, SWEEP, LLAMA, PR_BODY):
            text = _text(path)
            keys = top_level_keys(text)
            for key in ("name", "on", "permissions", "jobs"):
                self.assertIn(key, keys, f"{path.name}: no top-level `{key}:`")
            self.assertTrue(job_ids(text), f"{path.name}: no jobs")
            self.assertNotIn("\t", text, f"{path.name}: YAML indentation must not use tabs")
            self.assertNotIn("\r", text, f"{path.name}: CRLF in a workflow file")

    def test_no_runner_context_in_a_job_level_env(self):
        # `runner` is not a legal context at jobs.<id>.env: GitHub rejects the whole file
        # ("Invalid workflow file") and the run shows zero jobs — the failure this guards against.
        self.assertTrue(job_env_lines(_text(GATE)), "gate has no job-level env to check")
        for path in (GATE, SWEEP, LLAMA, PR_BODY):
            for line in job_env_lines(_text(path)):
                self.assertNotIn("${{ runner.", line,
                                 f"{path.name}: runner context in a job-level env: {line.strip()}")

    def test_no_cluster_identifiers_and_no_literal_credentials(self):
        for path in (GATE, SWEEP, LLAMA, PR_BODY):
            text = _text(path)
            self.assertEqual(identifier_findings(text), [], f"{path.name}: cluster identifiers")
            # Every credential field is a secrets.* reference, never a literal. (No lookahead:
            # `\s*` backtracks past the space and defeats one — compare the value instead.)
            for m in re.finditer(r"(?m)^\s+[A-Z_]*(?:TOKEN|PASSWORD|USERNAME)\s*:\s*(.+)$", text):
                self.assertTrue(m.group(1).startswith("${{ secrets."),
                                f"{path.name}: literal credential in {m.group(0).strip()}")


class Gate(unittest.TestCase):
    def setUp(self):
        self.text = _text(GATE)

    def test_triggers_on_main_push_pull_request_and_release_tags(self):
        self.assertRegex(
            self.text,
            r'(?m)^  push:\n    branches: \[main\]\n    tags: \["autofactory-v\*"\]\n  pull_request:$',
        )

    def test_runs_the_documented_gate_verbatim(self):
        for fragment in (
            "uv sync",
            "uv run python -B -m unittest discover -s tests",
            "for f in recipes/*/*.yaml; do",
            "sparkrun recipe validate",
            'for s in mods/*/*.sh recipes/*/mods/*/*.sh autofactory/bin/*; do bash -n "$s"; done',
            "for p in mods/*/*.py recipes/*/mods/*/*.py tools/*.py plugins/*.py; do",
            "-m py_compile",
            "find mods recipes tools tests plugins -name __pycache__ -type d -exec rm -rf {} +",
        ):
            self.assertIn(fragment, self.text, fragment)

    def test_validate_step_degrades_honestly(self):
        """No sparkrun on the runner must be a printed SKIPPED, not a red or a silent green."""
        blocks = [b for b in step_blocks(self.text) if "recipes/*/*.yaml" in b]
        self.assertTrue(blocks, "no step validates recipes/*/*.yaml")
        block = blocks[0]
        self.assertIn("SKIPPED: sparkrun not installable in CI", block)
        self.assertIn("exit 0", block)
        self.assertIn('HOME="$SPARKRUN_HOME"', block, "every sparkrun call needs a HOME override")

    def test_ci_is_x86_only_and_says_so(self):
        self.assertIn("runs-on: ubuntu-latest", self.text)
        self.assertNotIn("runs-on: self-hosted", self.text,
                         "the arm64 build must not live in the gate")
        self.assertIn("CI never bumps a model pin", self.text)

    def test_gate_can_be_dispatched_manually(self):
        self.assertIn("workflow_dispatch:", self.text, "`gh workflow run gate.yml` needs it")

    def test_the_pr_body_check_is_not_part_of_the_gate(self):
        # A description edit must not buy a full suite run: the check has its own workflow.
        self.assertNotIn("  pr-body:", self.text)
        self.assertNotIn("tools/check-pr-body.py", self.text)

    def test_sync_failure_falls_back_to_the_runner_python(self):
        blocks = [b for b in step_blocks(self.text) if "uv sync --frozen" in b]
        self.assertTrue(blocks, "no uv sync step")
        self.assertIn("continue-on-error: true", blocks[0])
        self.assertIn("python3 -B -m unittest discover -s tests", self.text)

    def test_uv_setup_failure_is_tolerated_end_to_end(self):
        self.assertEqual(uv_tolerance_findings(self.text), [])


class PrBody(unittest.TestCase):
    """The description check is cheap, so it runs on an edit, and only on those events."""

    def setUp(self):
        self.text = _text(PR_BODY)

    def test_a_body_edit_re_runs_the_check(self):
        self.assertEqual(pull_request_types(self.text),
                         ["opened", "synchronize", "reopened", "edited"])

    def test_dropping_edited_is_caught(self):
        # Mutation control: the default types are exactly what the split exists to escape.
        mutated = self.text.replace("edited", "")
        self.assertEqual(pull_request_types(mutated),
                         ["opened", "synchronize", "reopened"])
        self.assertNotIn("edited", pull_request_types(mutated))

    def test_the_merge_queue_has_no_body_to_judge(self):
        self.assertNotRegex(self.text, r"(?m)^  merge_group:")

    def test_dependency_bot_descriptions_are_skipped(self):
        for login in ("dependabot[bot]", "renovate[bot]"):
            self.assertIn(login, self.text, login)

    def test_rapid_edits_supersede_instead_of_piling_up(self):
        self.assertEqual(pr_body_concurrency_findings(self.text), [])
        # Mutation control: either half dropped is found by the same guard.
        self.assertTrue(pr_body_concurrency_findings(
            self.text.replace("cancel-in-progress: true", "cancel-in-progress: false")))
        self.assertTrue(pr_body_concurrency_findings(
            self.text.replace("group: pr-body-${{ github.event.pull_request.number }}",
                              "group: pr-body")))

    def test_the_body_reaches_the_checker_through_the_environment(self):
        blocks = [b for b in step_blocks(self.text) if "check-pr-body.py" in b]
        self.assertEqual(len(blocks), 1, "exactly one checker step")
        block = blocks[0]
        self.assertIn("PR_BODY: ${{ github.event.pull_request.body }}", block)
        self.assertIn("printf '%s' \"$PR_BODY\" | python3 -B tools/check-pr-body.py", block)
        # One occurrence, in `env:`: an edited body is attacker-controlled text and must not
        # become part of the command line.
        self.assertEqual(self.text.count("${{ github.event.pull_request.body }}"), 1)


class RefreshSweep(unittest.TestCase):
    def setUp(self):
        self.text = _text(SWEEP)

    def test_schedule_and_manual_inputs(self):
        self.assertRegex(self.text, r'(?m)^    - cron: "17 6 \* \* \*"$')
        self.assertIn("workflow_dispatch:", self.text)
        for name in ("exit_code_on_drift:", "apply:"):
            self.assertIn(name, self.text, name)
        self.assertRegex(self.text, r"(?m)^      apply:\n(?:        .*\n)+        default: false$")
        # Drift is the registry's normal state: the run stays green unless a human re-arms it.
        self.assertRegex(
            self.text,
            r"(?m)^      exit_code_on_drift:\n(?:        .*\n)+        default: false$")

    def test_exit_code_contract_and_artifact(self):
        self.assertIn("tools/refresh-sweep.py --json sweep.json --markdown sweep.md --exit-code",
                      self.text)
        self.assertIn("actions/upload-artifact", self.text)
        self.assertIn("if: always()", self.text)
        self.assertIn("1 = drift, 2 = could not run", self.text)

    def test_one_tracking_issue_with_distinct_titles(self):
        self.assertIn("pin-drift", self.text)
        self.assertIn("Pin drift found by refresh-sweep", self.text)
        self.assertIn("Refresh sweep could not run", self.text)
        self.assertIn("gh issue edit", self.text, "must update the open issue, not add one a day")

    def test_the_issue_path_skips_when_issues_are_disabled(self):
        # Measured: this repository has has_issues=false, and an unconditional `gh issue create`
        # turned every sweep run red. The fallback signal is the run summary.
        blocks = [b for b in step_blocks(self.text) if "gh issue edit" in b]
        self.assertTrue(blocks, "no issue-upsert step")
        self.assertIn("hasIssuesEnabled", blocks[0])
        self.assertIn("SKIPPED: repository issues are disabled", blocks[0])

    def test_sweep_never_fails_a_run_on_drift(self):
        self.assertIn("FAIL_ON_DRIFT: ${{ inputs.exit_code_on_drift }}", self.text)
        self.assertEqual(nonzero_exit_blocks(self.text), [],
                         "a step can fail the run without the opt-in guard")
        self.assertIn("GITHUB_STEP_SUMMARY", self.text, "the report must land in the summary")
        self.assertIn("sweep-broken", self.text, "exit 2 must be label-distinct, not an email")

    def test_the_daily_signal_is_a_retained_artifact_and_a_summary_marker(self):
        # Nobody subscribes to a green run: the artifact is the retained copy and the summary's
        # first line is the stable, greppable marker a session can look for.
        self.assertIn("sweep-marker.py", self.text)
        self.assertRegex(self.text, r"(?m)^          name: refresh-sweep$")
        self.assertIn("retention-days: 90", self.text)
        self.assertIn("gh run download", self.text)

    def test_the_marker_line_is_well_formed(self):
        script = _text(MARKER_SCRIPT)
        imports = set(re.findall(r"(?m)^import ([a-z_.]+)", script))
        self.assertLessEqual(imports, {"json", "sys"}, imports)
        self.assertIn("pin-drift:", script)
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "sweep.json"
            report.write_text(json.dumps({
                "generated_at": "2026-10-22T06:09:42Z", "exit_code": 1, "gated": [{}] * 12,
                "totals": {"recipes": 52, "model_pins": 59, "container_pins": 52,
                           "build_inputs": 13, "accepted": 8},
            }), encoding="utf-8")
            out = subprocess.run([sys.executable, "-B", str(MARKER_SCRIPT), str(report)],
                                 capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertTrue(out.stdout.startswith("pin-drift: 12 rows (8 accepted) | exit 1 |"),
                            out.stdout)
            # An unreadable report must still be a marker, not a failed step.
            broken = subprocess.run([sys.executable, "-B", str(MARKER_SCRIPT),
                                     str(Path(tmp) / "absent.json")],
                                    capture_output=True, text=True)
            self.assertEqual(broken.returncode, 0, broken.stderr)
            self.assertIn("pin-drift: report unreadable", broken.stdout)

    def test_apply_is_guarded_and_nothing_commits_or_pushes(self):
        self.assertIn("APPLY: ${{ inputs.apply }}", self.text)
        self.assertEqual(unguarded_apply_steps(self.text), [],
                         "a step passes --apply without the apply guard")
        for forbidden in ("git commit", "git push", "git add"):
            self.assertNotIn(forbidden, self.text)


class DocsSignal(unittest.TestCase):
    def test_agents_states_where_the_daily_signal_lands(self):
        agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        for needle in ("refresh-sweep", "retention", "pin-drift:", "has_issues=true",
                       "container-only"):
            self.assertIn(needle, agents, needle)


class LlamaCppEngine(unittest.TestCase):
    def setUp(self):
        self.text = _text(LLAMA)
        start = self.text.index("  report:")
        end = self.text.index("  build:")
        self.report = self.text[start:end]
        self.build = self.text[end:]

    def test_report_never_fails_and_never_builds(self):
        self.assertIn("runs-on: ubuntu-latest", self.report)
        self.assertIn(".github/scripts/llamacpp-engine-report.py", self.report)
        self.assertNotIn("docker build", self.report)

    def test_build_runs_on_a_hosted_runner_for_dispatch_and_build_input_pushes(self):
        self.assertEqual(hosted_runner_findings(self.text), [])
        self.assertEqual(build_trigger_findings(self.text), [])
        self.assertIn("no GPU is needed", self.text,
                      "the header must say why a GPU-less hosted runner can build this")
        self.assertIn("cuobjdump", self.text, "the arch gate is cuobjdump on the binary")
        self.assertIn("--build-arg LLAMA_REF=", self.build)
        self.assertIn("recipes/explore/Dockerfile.llamacpp-upstream", self.build)
        self.assertIn("GITHUB_STEP_SUMMARY", self.build, "the digest must land in the run summary")
        self.assertIn("fail-fast: false", self.build,
                      "one failed leg must not cancel legs that already pushed")
        legs = matrix_legs(self.text)
        self.assertEqual(len(legs), 3, f"the build matrix must carry three legs: {legs}")
        self.assertEqual(legs[0]["tag"], "",
                         "the upstream leg derives its tag from the build ref")
        self.assertIn("inputs.llama_ref", legs[0]["ref"],
                      "a manual dispatch must still override the pinned upstream ref")
        self.assertRegex(legs[0]["ref"], r"'[0-9a-f]{40}'",
                         "the push trigger must default to a full 40-hex upstream ref")
        self.assertEqual(
            {leg["tag"] for leg in legs[1:]},
            {"kolibri1-0.4.0-68fa28b-cu135", "decision2-3c64a58-cu135"},
            "the two fork legs must publish the documented tags",
        )
        for leg in legs[1:]:
            self.assertRegex(leg["ref"], r"^[0-9a-f]{40}$",
                             f"{leg['tag']}: the tag must name a full commit")
        self.assertEqual(fork_ref_drift_findings(self.text), [],
                         "a fork leg's ref must equal its Dockerfile ARG LLAMA_REF default")
        self.assertEqual(
            set(re.findall(r"ghcr\.io/[a-z0-9./-]+", self.build)),
            {"ghcr.io/littlecedar/dgx-spark-llama-cpp"},
            "every tag must land in the one already-public package",
        )

    def test_build_prunes_disk_and_refuses_under_the_floor(self):
        # A hosted arm64 runner has ~14 GB free on `/`; the CUDA devel stage plus the compile is
        # over that, so the job fails loudly before `docker build` rather than mid-link.
        self.assertEqual(disk_floor_findings(self.text), [])
        self.assertLess(self.text.index("df -h /"),
                        self.text.index("name: Build and push the pinned llama.cpp image"),
                        "the preflight must run before the build step, not after it")
        self.assertLess(self.text.index("name: Check the build ref"),
                        self.text.index("name: Build and push the pinned llama.cpp image"),
                        "the ref check must run before the build step, not after it")

    def test_build_pushes_to_ghcr_on_the_runs_own_token(self):
        self.assertEqual(push_findings(self.text), [])
        self.assertIn("ghcr.io", self.text, "the header must name the registry the image lands in")

    def test_report_script_is_stdlib_only_and_non_fatal(self):
        text = _text(REPORT_SCRIPT)
        imports = set(re.findall(r"(?m)^import ([a-z_.]+)", text))
        self.assertTrue(imports, "no imports found")
        self.assertLessEqual(imports, {"json", "os", "pathlib", "re", "urllib.request"}, imports)
        self.assertIn("except Exception", text, "a failed probe must be printed, not fatal")
        for probe in ("graph_mtp", "kolibri1.cpp", "vllm-decision2.cpp", "121a-real", "behind_by"):
            self.assertIn(probe, text, probe)


class Docs(unittest.TestCase):
    def test_the_no_ci_claim_is_gone(self):
        agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8").lower()
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8").lower()
        self.assertNotIn("no `.github/`", agents)
        self.assertNotIn("no ci, no pre-commit", agents)
        for workflow in ("gate.yml", "refresh-sweep.yml", "llamacpp-engine.yml"):
            self.assertIn(workflow, agents, workflow)
            self.assertIn(workflow, readme, workflow)


class NegativeControls(unittest.TestCase):
    """Each control proves its guard fires on the pre-fix or broken text."""

    def test_missing_jobs_block_raises(self):
        with self.assertRaises(AssertionError):
            job_ids("name: x\non: push\npermissions:\n  contents: read\n")

    def test_empty_step_list_raises(self):
        with self.assertRaises(AssertionError):
            step_blocks("name: x\njobs:\n  a:\n    runs-on: ubuntu-latest\n")

    def test_missing_workflow_file_raises(self):
        with self.assertRaises(AssertionError):
            _text(WORKFLOWS / "does-not-exist.yml")

    def test_unguarded_apply_step_is_caught(self):
        text = _text(SWEEP)
        self.assertEqual(unguarded_apply_steps(text), [])
        broken = text.replace("env.APPLY == 'true'", "true")
        self.assertTrue(unguarded_apply_steps(broken),
                        "removing the apply guard must be caught")

    def test_job_env_runner_context_is_caught(self):
        broken = _text(GATE).replace("${{ github.workspace }}/.local/sparkrun-home",
                                     "${{ runner.temp }}/sparkrun-home")
        self.assertTrue([ln for ln in job_env_lines(broken) if "${{ runner." in ln],
                        "the compile-breaking job-level env must be caught")

    def test_unguarded_failing_step_is_caught(self):
        text = _text(SWEEP)
        self.assertEqual(nonzero_exit_blocks(text), [])
        broken = text.replace("env.FAIL_ON_DRIFT == 'true'", "true")
        self.assertTrue(nonzero_exit_blocks(broken),
                        "a step that can fail the run must be caught")

    def test_required_uv_setup_is_caught(self):
        text = _text(GATE)
        self.assertEqual(uv_tolerance_findings(text), [])
        broken = re.sub(r"(        id: uv\n)(?:        #.*\n)*        continue-on-error: true\n",
                        r"\1", text, count=1)
        self.assertNotEqual(broken, text, "the mutation must change the text")
        self.assertIn("setup-uv is required, not tolerated", uv_tolerance_findings(broken))

    def test_cluster_identifier_is_caught(self):
        text = _text(GATE)
        self.assertEqual(identifier_findings(text), [])
        self.assertTrue(identifier_findings(text + "\n# spark-head.internal.littlecedar.net\n"))

    def test_repo_root_is_the_tree_this_test_lives_in(self):
        self.assertTrue((REPO_ROOT / "AGENTS.md").is_file(), REPO_ROOT)

    def test_self_hosted_label_array_is_caught(self):
        text = _text(LLAMA)
        self.assertEqual(hosted_runner_findings(text), [])
        broken = (text.replace("runs-on: ubuntu-24.04-arm",
                               "runs-on: [self-hosted, linux, arm64, dgx-spark]")
                      .replace("if: github.event_name == 'workflow_dispatch' || github.event_name == 'push'",
                               "if: vars.ARM64_RUNNER_ENABLED == 'true'"))
        self.assertEqual(len(hosted_runner_findings(broken)), 4,
                         "the pre-fix runner gate must trip every needle")

    def test_a_missing_build_input_push_trigger_is_caught(self):
        text = _text(LLAMA)
        self.assertEqual(build_trigger_findings(text), [])
        broken = text.replace("  push:\n", "  pull_request:\n", 1)
        self.assertNotEqual(broken, text, "the mutation must change the text")
        self.assertTrue(build_trigger_findings(broken),
                        "a push that changes a Dockerfile must rebuild without a human dispatch")

    def test_a_docker_hub_push_is_caught(self):
        text = _text(LLAMA)
        self.assertEqual(push_findings(text), [])
        broken = (text.replace('IMAGE="ghcr.io/littlecedar/dgx-spark-llama-cpp:upstream-$SHORT"',
                               'IMAGE="littlecedar/dgx-spark-llama-cpp:upstream-$SHORT"')
                      .replace('echo "$GITHUB_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR"',
                               'echo "$DOCKERHUB_TOKEN" | docker login -u "$DOCKERHUB_USERNAME"')
                      .replace("  packages: write", "")
                      .replace("GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}",
                               "DOCKERHUB_TOKEN: ${{ secrets.DOCKERHUB_TOKEN }}"))
        self.assertEqual(len(push_findings(broken)), 5,
                         "the pre-GHCR push shape must trip every needle")
        # The fork legs' literal refs are provenance anchors: drifting one from its Dockerfile's
        # ARG default would publish an image whose tag names the wrong commit.
        self.assertEqual(fork_ref_drift_findings(text), [])
        drifted = text.replace("68fa28b564f09a2bfa4ee590da35b6f55defae59", "0" * 40, 1)
        self.assertNotEqual(drifted, text, "the mutation must change the text")
        self.assertTrue(fork_ref_drift_findings(drifted),
                        "a fork leg ref that no longer matches its Dockerfile must be caught")

    def test_disk_preflight_without_the_refusal_is_caught(self):
        text = _text(LLAMA)
        self.assertEqual(disk_floor_findings(text), [])
        self.assertTrue(disk_floor_findings(text.replace('if [ "$FREE_GB" -lt 20 ]; then', "")),
                        "a preflight that never refuses a nearly-full disk must be caught")
        self.assertTrue(disk_floor_findings(text.replace("/opt/hostedtoolcache", "")),
                        "a preflight missing a prune path must be caught")


if __name__ == "__main__":
    unittest.main()

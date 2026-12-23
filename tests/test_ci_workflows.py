"""Guards over `.github/`: the four workflows exist, parse as workflow-shaped YAML text, and keep
the promises their comments make (x86-only gate, no silently-green job, no cluster identifiers).

The repo is stdlib-only by design and carries no PyYAML, so this parses the workflow files as
TEXT: top-level keys at column 0, job ids at two spaces under `jobs:` (or one space under
`jobs:`), steps as `      - ` blocks. A missing or empty structure RAISES; it never passes
vacuously. Every guard has a negative control that mutates text in memory.
"""
import json
import os
import re
import shutil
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
BUILD = WORKFLOWS / "llamacpp-build.yml"
PR_BODY = WORKFLOWS / "pr-body.yml"
REPORT_SCRIPT = REPO_ROOT / ".github" / "scripts" / "llamacpp-engine-report.py"
MARKER_SCRIPT = REPO_ROOT / ".github" / "scripts" / "sweep-marker.py"
CHANGES_SCRIPT = REPO_ROOT / ".github" / "scripts" / "llamacpp-changes.py"

FAKE_GH = """#!/usr/bin/env python3
import os, pathlib, shutil, sys
args = sys.argv[1:]
state = pathlib.Path(os.environ["FAKE_GH_STATE"])
with (state / "log").open("a") as fh:
    fh.write(" ".join(args) + "\\n")
if args[:2] == ["repo", "view"]:
    print("true")
elif args[:2] == ["issue", "list"]:
    number = state / "number"
    if number.exists():
        print(number.read_text().strip())
elif args[:2] == ["issue", "edit"]:
    if "--title" in args:
        (state / "title").write_text(args[args.index("--title") + 1])
    if "--body-file" in args:
        shutil.copy(pathlib.Path(args[args.index("--body-file") + 1]),
                    state / "body.md")
elif args[:2] == ["issue", "create"]:
    (state / "number").write_text("1\\n")
    if "--title" in args:
        (state / "title").write_text(args[args.index("--title") + 1])
    if "--body-file" in args:
        shutil.copy(pathlib.Path(args[args.index("--body-file") + 1]),
                    state / "body.md")
"""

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
    """Reasons a rapid edit series would cancel the required check instead of queueing.

    pr-body is a required check: cancelling the in-flight run leaves the head BLOCKED with
    `pr-body: CANCELLED` even when the description is correct (hit on 176 and 181)."""
    findings = []
    if "cancel-in-progress: true" in text:
        findings.append("a required check cancels its own in-flight run")
    if "cancel-in-progress: false" not in text:
        findings.append("no cancel-in-progress: false")
    if "group: pr-body-${{ github.event.pull_request.number }}" not in text:
        findings.append("no per-PR concurrency group")
    return findings


#: Workflows whose job is a required branch-protection check.
REQUIRED_CHECK_WORKFLOWS = ("gate.yml", "pr-body.yml")

#: Tests that read tracked prose/spec docs. A docs-only change must run all of these
#: in the small docs bundle, never the full repo or autofactory matrices.
DOC_GUARD_MODULES = (
    "tests.test_readme_links",        # README.md
    "tests.test_ci_workflows",        # AGENTS.md, workflow files
    "tests.test_aneda_doc",           # recipes/ds4/ANEDA-WEIGHTLESS-PICOM.md
    "tests.test_check_pr_body",       # .github/pull_request_template.md
    "tests.test_mistral_recipes",     # recipes/mistral/README.md + root README
    "tests.test_weightless_recipes",  # weightless lanes' README.md docs
    "tests.test_qwen4_ple_local_mod",  # recipes/qwen4/.../README.md
    "tests.test_cache_audit",         # mad-science/STORAGE-POLICY.md + README.md
    "tests.test_mechanics_cites",     # recipes/MECHANICS.md
)


def required_check_cancel_findings(text, workflow):
    """A required-check workflow must not cancel a per-PR run (the newest run still decides)."""
    findings = []
    block = re.search(r"(?ms)^concurrency:\n(.*?)(?=^\S|\Z)", text)
    if block is None:
        return findings
    body = block.group(1)
    group = re.search(r"(?m)^  group:[ \t]*(.+?)[ \t]*$", body)
    cancel = re.search(r"(?m)^  cancel-in-progress:[ \t]*(\S+)[ \t]*$", body)
    if group and "pull_request" in group.group(1) and cancel and cancel.group(1) == "true":
        findings.append(f"{workflow}: a required check cancels its per-PR run")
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


def run_body(text, name_fragment):
    """The `run: |` body of the step whose `- name:` line contains the fragment."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines)
                 if line.strip().startswith("- name:") and name_fragment in line)
    run = next(k for k in range(start, len(lines)) if lines[k].strip() == "run: |")
    indent = len(lines[run]) - len(lines[run].lstrip()) + 2
    body = []
    for line in lines[run + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        body.append(line[indent:] if line.strip() else "")
    return "\n".join(body)


def docs_job_modules(text):
    """Test module ids named by the docs job."""
    return set(re.findall(r"tests\.test_[a-z0-9_]+", job_block(text, "docs")))


def job_block(text, name):
    """One job's lines, from its `  name:` to the next job id; a missing job RAISES."""
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if re.fullmatch(rf"  {re.escape(name)}:", line):
            start = i
            break
    if start is None:
        raise AssertionError(f"no job `{name}`")
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if re.fullmatch(r" {1,2}[A-Za-z0-9_-]+:", lines[i]):
            end = i
            break
    return "\n".join(lines[start:end])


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
    # `uv run` syncs the project itself, so a standalone `uv sync` is no longer
    # required; what must hold is that every step calling uv degrades with it.
    for block in step_blocks(text):
        # Comments carry prose about uv (`uv run` cost, `uv sync` above); only code counts.
        code = "\n".join(ln for ln in block.splitlines() if not ln.lstrip().startswith("#"))
        if re.search(r"\buv (sync|run|tool|pip)\b", code) \
                and "steps.uv.outcome" not in block:
            findings.append("a uv step is not gated on the uv step")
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


def push_findings(build_text, engine_text):
    """The built image goes to GHCR on the run's own token: a `packages: write`-less job fails 403
    after the arm64 build, and a Docker Hub credential path needs a secret nobody has to store."""
    build = build_text
    text = engine_text
    findings = []
    if 'IMAGE="ghcr.io/littlecedar/littlecedar-llamacpp:upstream-$SHORT-$BUILD_DATE"' not in build:
        findings.append("build job does not tag ghcr.io/littlecedar/littlecedar-llamacpp")
    if not re.search(r"(?m)^  packages: write", text[text.index("\npermissions:"):text.index("jobs:")]):
        findings.append("no workflow-level `packages: write`")
    if 'docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin' not in build:
        findings.append("no GHCR login as the run's actor")
    if "GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}" not in build:
        findings.append("the login does not draw on secrets.GITHUB_TOKEN")
    if "DOCKERHUB" in (text + build).upper():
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


#: The one definition every job's `runs-on` must resolve through. A host change edits the
#: repository variable RUNNER_LABELS (a JSON array), never a workflow file.
RUNNER = "${{ fromJSON(vars.RUNNER_LABELS || '[\"self-hosted\"]') }}"

#: "workflow:job" -> why that job genuinely cannot run on the self-hosted host. The runner is
#: amd64 with no QEMU, so the arm64 image build is the one job that stays on a hosted arm64 image.
HOSTED_EXCEPTIONS: dict[str, str] = {
    "llamacpp-build.yml:build": "arm64 image build: the self-hosted runner is amd64 and has no "
                               "QEMU, so the Dockerfile's arch gate needs ubuntu-24.04-arm",
}


def job_blocks(text):
    """{job id: body text} under `jobs:`; a `jobs:` with no job RAISES."""
    lines = text.splitlines()
    if "jobs:" not in lines:
        raise AssertionError("no top-level `jobs:` line")
    jobs, cur = {}, None
    for line in lines[lines.index("jobs:") + 1:]:
        if line and not line.startswith(" "):
            break
        match = re.fullmatch(r" {1,2}([A-Za-z0-9_-]+):[ \t]*", line)
        if match:
            cur = match.group(1)
            jobs[cur] = []
        elif cur is not None:
            jobs[cur].append(line)
    if not jobs:
        raise AssertionError("`jobs:` with no job ids")
    return {job: "\n".join(body) for job, body in jobs.items()}


def runs_on_findings(text, workflow="?", exceptions=None):
    """Every job must take its runner from RUNNER; a reusable-workflow call (`uses:`) is checked
    in the callee's own file. A literal label is allowed only for a key in `exceptions`."""
    exceptions = HOSTED_EXCEPTIONS if exceptions is None else exceptions
    findings = []
    for job, body in job_blocks(text).items():
        key = f"{workflow}:{job}"
        match = re.search(r"(?m)^    runs-on:[ \t]*(.+?)[ \t]*$", body)
        if match is None:
            if re.search(r"(?m)^    uses:", body):
                continue
            findings.append(f"{key} has no runs-on")
        elif match.group(1) != RUNNER and key not in exceptions:
            findings.append(f"{key} keeps a literal runner label: {match.group(1)}")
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


def build_jobs(text):
    """The three per-leg caller jobs as dicts (`job`, `tag`, `dockerfile`, `ref`, `needs`, `if`).

    Parsed as text like the rest of this module: a job starts at `  build-<leg>:` and ends at the
    next two-space key. A missing field RAISES rather than passing with a partial dict.
    """
    jobs = []
    for match in re.finditer(r"(?m)^  build-([a-z0-9]+):\n", text):
        block = text[match.end():]
        end = re.search(r"(?m)^  [A-Za-z0-9_-]+:", block)
        block = block[:end.start()] if end else block
        job = {"job": match.group(1)}
        for key in ("tag", "dockerfile", "ref"):
            found = re.search(rf"(?m)^      {key}: (.+)$", block)
            if found is None:
                raise AssertionError(f"`build-{match.group(1)}` has no `{key}:` input")
            job[key] = found.group(1).strip().strip('"')
        for key in ("needs", "if"):
            found = re.search(rf"(?m)^    {key}: (.+)$", block)
            if found is None:
                raise AssertionError(f"`build-{match.group(1)}` has no `{key}:`")
            job[key] = found.group(1).strip()
        jobs.append(job)
    if len(jobs) != 3:
        raise AssertionError(f"expected three build-* jobs, found {len(jobs)}")
    return jobs


def changes_gate_findings(text):
    """Every build job must depend on the `changes` job's own output, not on the others'."""
    findings = []
    if "  changes:\n" not in text:
        findings.append("no `changes` job")
    for job in build_jobs(text):
        leg = job["job"]
        if job["needs"] != "changes":
            findings.append(f"build-{leg} does not need `changes`")
        if f"needs.changes.outputs.{leg} == 'true'" not in job["if"]:
            findings.append(f"build-{leg} is not gated on `needs.changes.outputs.{leg}`")
        if f"      {leg}: ${{{{ steps.filter.outputs.{leg} }}}}" not in text:
            findings.append(f"changes job does not output `{leg}`")
    return findings


def declared_filters(text):
    """The changes step's declared filters as {name: value or [lines]}; a missing one RAISES."""
    start = text.index("        env:\n", text.index("  changes:"))
    end = text.index("        run: |", start)
    filters = {}
    lines = text[start:end].splitlines()
    index = 0
    while index < len(lines):
        blockhead = re.fullmatch(r"          ([A-Z0-9_]+): \|$", lines[index])
        if blockhead:
            values = []
            index += 1
            while index < len(lines) and re.fullmatch(r"            \S.*$", lines[index]):
                values.append(lines[index].strip())
                index += 1
            filters[blockhead.group(1)] = values
            continue
        single = re.fullmatch(r"          ([A-Z0-9_]+): (.+)$", lines[index])
        if single:
            filters[single.group(1)] = single.group(2).strip()
        index += 1
    for key in ("SHARED_PATHS", "UPSTREAM_PATHS", "UPSTREAM_TAG",
                "KOLIBRI1_PATHS", "KOLIBRI1_TAG", "DECISION2_PATHS", "DECISION2_TAG"):
        if key not in filters:
            raise AssertionError(f"changes step declares no `{key}`")
    return filters


def run_changes_filter(filters, paths):
    """Run the declared script with the declared filters over a changed-path list."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({k: ("\n".join(v) if isinstance(v, list) else v) for k, v in filters.items()})
    out = subprocess.run([sys.executable, "-B", str(CHANGES_SCRIPT)],
                         input="\n".join(paths), capture_output=True, text=True,
                         env=env, cwd=str(REPO_ROOT))
    if out.returncode != 0:
        raise AssertionError(f"llamacpp-changes.py failed: {out.stderr}")
    return dict(line.split("=") for line in out.stdout.splitlines())


def fork_ref_drift_findings(text):
    """Each fork leg's literal ref must equal its Dockerfile's `ARG LLAMA_REF` default(s).

    A fork tag names its commit (`kolibri1-0.4.0-68fa28b-cu135`); editing the Dockerfile default
    without the matrix ref, or the matrix ref without the default, would publish an image whose
    tag is a lie. The upstream leg is exempt: its ref comes from the dispatch input.
    """
    findings = []
    for leg in build_jobs(text):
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
                f"!= build ref {leg['ref']}")
    return findings


class WorkflowFiles(unittest.TestCase):
    def test_the_five_workflows_exist(self):
        for path in (GATE, SWEEP, LLAMA, PR_BODY, BUILD):
            self.assertTrue(path.is_file(), f"missing {path.relative_to(REPO_ROOT)}")

    def test_only_the_five_workflow_files_exist(self):
        # A conflict copy (`*.sync-conflict-*.yml`) in this directory would be loaded by
        # GitHub as a sixth workflow — a second nightly sweep — so the listing is exact.
        self.assertEqual(sorted(p.name for p in WORKFLOWS.iterdir()),
                         ["gate.yml", "llamacpp-build.yml", "llamacpp-engine.yml",
                          "pr-body.yml", "refresh-sweep.yml"])

    def test_each_is_workflow_shaped(self):
        for path in (GATE, SWEEP, LLAMA, PR_BODY, BUILD):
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
        for path in (GATE, SWEEP, LLAMA, PR_BODY, BUILD):
            for line in job_env_lines(_text(path)):
                self.assertNotIn("${{ runner.", line,
                                 f"{path.name}: runner context in a job-level env: {line.strip()}")

    def test_no_cluster_identifiers_and_no_literal_credentials(self):
        for path in (GATE, SWEEP, LLAMA, PR_BODY, BUILD):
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
            "tools/ci-shards.py shard --suite repo",
            "tools/ci-shards.py shard --suite autofactory",
            "tools/ci-shards.py shard --suite validate",
            "$PY -B -m unittest $ids",
            'PY="uv run python"',
            "sparkrun recipe validate",
            'for s in mods/*/*.sh recipes/*/mods/*/*.sh autofactory/bin/*; do bash -n "$s"; done',
            "-m py_compile",
            "find mods recipes tools tests plugins autofactory -name __pycache__ -type d -exec rm -rf {} +",
        ):
            self.assertIn(fragment, self.text, fragment)

    def test_py_compile_is_one_invocation(self):
        """Per-file `uv run` cost 89 s (0.4 s of process start each); batched it is 2 s."""
        blocks = [b for b in step_blocks(self.text) if "-m py_compile" in b]
        self.assertTrue(blocks, "no py_compile step")
        self.assertIn("$PY -m py_compile $files", blocks[0])
        self.assertNotIn("for p in", blocks[0], "a per-file loop is back")

    def test_validate_step_degrades_honestly(self):
        """No sparkrun on the runner must be a printed SKIPPED, not a red or a silent green."""
        blocks = [b for b in step_blocks(self.text) if "sparkrun recipe validate" in b]
        self.assertTrue(blocks, "no step validates recipes")
        block = blocks[0]
        self.assertIn("SKIPPED: sparkrun not installable in CI", block)
        self.assertIn("exit 0", block)
        self.assertIn('HOME="$SPARKRUN_HOME"', block, "every sparkrun call needs a HOME override")

    def test_gate_runs_on_the_one_runner_definition(self):
        self.assertEqual(runs_on_findings(self.text, "gate"), [])
        self.assertNotIn("runs-on: ubuntu-latest", self.text)
        self.assertIn("CI never bumps a model pin", self.text)

    def test_gate_can_be_dispatched_manually(self):
        self.assertIn("workflow_dispatch:", self.text, "`gh workflow run gate.yml` needs it")

    def test_the_pr_body_check_is_not_part_of_the_gate(self):
        # A description edit must not buy a full suite run: the check has its own workflow.
        self.assertNotIn("  pr-body:", self.text)
        self.assertNotIn("tools/check-pr-body.py", self.text)

    def test_sync_failure_falls_back_to_the_runner_python(self):
        # The one surviving `uv sync` is the autofactory project; the repo and syntax
        # jobs dropped theirs because `uv run` performs it.
        blocks = [b for b in step_blocks(self.text)
                  if any("uv sync" in ln for ln in b.splitlines()
                         if not ln.lstrip().startswith("#"))]
        self.assertTrue(blocks, "no uv sync step")
        self.assertIn("continue-on-error: true", blocks[0])
        self.assertIn('PY="python3"', self.text)
        self.assertIn("running the autofactory suite on the runner's python3", self.text)

    def test_uv_setup_failure_is_tolerated_end_to_end(self):
        self.assertEqual(uv_tolerance_findings(self.text), [])

    def test_the_required_check_is_one_always_run_aggregator(self):
        block = job_block(self.text, "gate")
        self.assertIn("if: always()", block)
        for needed in ("select", "guards", "syntax", "docs", "repo", "autofactory", "validate"):
            self.assertIn(needed, block, f"the aggregator does not need `{needed}`")
        self.assertIn("was selected for these changes but ended", block,
                      "a wanted bundle that did not run must be named and fatal")
        self.assertIn("not selected by the path filter", block,
                      "an excluded bundle must say why it did not run")
        self.assertIn('if [ "$SELECT" != "success" ]', block,
                      "an empty selection must not read as 'nothing was wanted'")
        self.assertIn("verdict docs", block, "the docs bundle has no verdict")
        self.assertIn('for flag in "$REPO" "$AUTO" "$VALIDATE" "$SYNTAX" "$DOCS"', block,
                      "the docs flag is not validated as a boolean")

    def test_each_bundle_is_gated_on_the_filter_and_the_guards_are_not(self):
        for bundle in ("repo", "autofactory", "validate", "syntax", "docs"):
            block = job_block(self.text, bundle)
            self.assertIn(f"needs.select.outputs.{bundle} == 'true'", block, bundle)
        guards = job_block(self.text, "guards")
        self.assertNotIn("if: needs.select", guards, "the repo-wide guards must always run")

    def test_the_docs_job_is_non_matrix_and_runs_every_doc_consumer(self):
        block = job_block(self.text, "docs")
        self.assertNotIn("matrix:", block, "the docs bundle must stay one small job")
        self.assertEqual(docs_job_modules(self.text), set(DOC_GUARD_MODULES))
        for module in DOC_GUARD_MODULES:
            path = REPO_ROOT / "tests" / f"{module.rsplit('.', 1)[1]}.py"
            self.assertTrue(path.is_file(), f"missing doc guard module {module}")
        broken = self.text.replace("            tests.test_mechanics_cites\n", "")
        self.assertNotEqual(broken, self.text)
        self.assertEqual(
            sorted(set(DOC_GUARD_MODULES) - docs_job_modules(broken)),
            ["tests.test_mechanics_cites"],
            "dropping a doc guard from the docs bundle must be caught",
        )

    def test_the_shard_counts_match_the_declared_matrices(self):
        for bundle, count in (("repo", 16), ("autofactory", 8), ("validate", 6)):
            block = job_block(self.text, bundle)
            shards = re.search(r"shard: \[([0-9, ]+)\]", block)
            self.assertIsNotNone(shards, f"{bundle}: no shard matrix")
            declared = [int(n) for n in shards.group(1).split(",")]
            self.assertEqual(declared, list(range(1, count + 1)), bundle)
            self.assertIn(f"--shards {count}", block, bundle)

    def test_a_scoped_diff_uses_pr_merge_group_or_push_base_and_falls_back_to_all(self):
        block = job_block(self.text, "select")
        self.assertIn("github.event.pull_request.base.sha", block)
        self.assertIn("github.event.merge_group.base_sha", block)
        self.assertIn("github.event.before", block)
        self.assertIn('if [ "$EVENT" = pull_request ] || [ "$EVENT" = merge_group ]', block)
        self.assertIn('elif [ "$EVENT" = push ] && [ "${REF_TYPE:-}" != tag ]', block)
        self.assertIn('git fetch --no-tags --quiet --depth=1 origin "$BASE_SHA"', block)
        self.assertIn('git diff --name-only "$BASE_SHA" HEAD', block)
        self.assertIn("changed=$(git ls-files)", block)
        self.assertIn("every bundle", block)

    def test_the_sparkrun_install_is_per_job(self):
        # Run 48462426411: eight jobs ran `uv tool install --force` into the same shared
        # ~/.local/share/uv/tools and left a shim with no tool env. A per-job dir is the
        # only safe shape on a shared-$HOME fleet.
        blocks = [b for b in step_blocks(self.text) if "uv tool install" in b]
        self.assertEqual(len(blocks), 3, "expected the repo, docs and validate installs")
        for block in blocks:
            self.assertIn("UV_TOOL_DIR: ${{ runner.temp }}", block)
            self.assertIn("UV_TOOL_BIN_DIR: ${{ runner.temp }}", block)

    def test_the_uv_cache_is_the_shared_runner_home(self):
        # Measured 2026-12-10, run 48462426411: eight repo jobs share one $HOME, so an
        # actions/cache restore over the live ~/.cache/uv left a sparkrun dist-info
        # WHEEL missing and a shard died with exit 2. The persistent shared $HOME is
        # the cache; setup-uv's own cache is off so it cannot re-introduce the extract.
        self.assertNotIn("- uses: actions/cache", self.text,
                         "a cache restore over the shared $HOME corrupted it")
        self.assertEqual(self.text.count("enable-cache: false"), 4)
        self.assertIn("SPARKRUN_COMMIT", self.text)


class Filter(unittest.TestCase):
    """The changed-path filter, run for real in a throwaway git repo."""

    def _git(self, cwd, *args):
        env = dict(os.environ, GIT_AUTHOR_NAME="ci", GIT_AUTHOR_EMAIL="ci@example.com",
                   GIT_COMMITTER_NAME="ci", GIT_COMMITTER_EMAIL="ci@example.com")
        done = subprocess.run(["git", "-C", str(cwd), *args], env=env,
                              capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def _write(self, repo, files):
        for name in files:
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x\n", encoding="utf-8")

    def run_filter(self, files, *, base_files=(), event="push", ref_type="",
                   base_sha="", use_base=False) -> dict[str, str]:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            self._git(repo, "init", "-q")
            self._write(repo, base_files)
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "--allow-empty", "-q", "-m", "base")
            base = self._git(repo, "rev-parse", "HEAD")
            self._write(repo, files)
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "--allow-empty", "-q", "-m", "change")
            if use_base:
                origin = Path(td) / "origin.git"
                self._git(Path(td), "init", "-q", "--bare", "origin.git")
                self._git(repo, "remote", "add", "origin", str(origin))
                self._git(repo, "push", "-q", "origin", "HEAD~1:refs/heads/main")
                if not base_sha:
                    base_sha = base
            out = repo / "gh_output"
            env = dict(os.environ, GITHUB_OUTPUT=str(out), EVENT=event,
                       REF_TYPE=ref_type, BASE_SHA=base_sha)
            script = run_body(_text(GATE), "Bundle selection")
            done = subprocess.run(["bash", "-c", script], cwd=str(repo), env=env,
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            return dict(line.split("=", 1) for line in out.read_text().splitlines())

    def assertBundle(self, flags, repo="false", autofactory="false", validate="false",
                     syntax="false", docs="false"):
        self.assertEqual(flags, {"repo": repo, "autofactory": autofactory,
                                 "validate": validate, "syntax": syntax, "docs": docs})

    def test_an_attic_doc_change_selects_nothing(self):
        self.assertBundle(self.run_filter(["attic/ds4/README.md"]))

    def test_docs_consumed_by_tests_select_only_docs(self):
        docs = (
            "README.md",
            "AGENTS.md",
            ".github/pull_request_template.md",
            "recipes/MECHANICS.md",
            "recipes/ds4/ANEDA-WEIGHTLESS-PICOM.md",
            "recipes/mistral/README.md",
            "recipes/qwen4/mods/stage-qwen38-ple-local/README.md",
            "mad-science/STORAGE-POLICY.md",
            "mad-science/README.md",
        )
        for path in docs:
            with self.subTest(path=path):
                self.assertBundle(
                    self.run_filter([path], use_base=True, event="pull_request"),
                    docs="true")

    def test_pure_docs_under_code_dirs_select_nothing(self):
        paths = (
            "autofactory/docs/ARCHITECTURE.md",
            "autofactory/AGENTS.md",
            "autofactory/APPMAP.md",
            "autofactory/CHANGELOG.md",
            "autofactory/autofactory/web/static/vendor/dagr/PROVENANCE.md",
            "mods/README.md",
            "mods/drop-caches/README.md",
            "tools/README.md",
            "benchmarking/README.md",
            "tuning/README.md",
            "plugins/README.md",
            ".githooks/README.md",
            "attic/ds4/README.md",
            "mad-science/TODO.md",
        )
        for path in paths:
            with self.subTest(path=path):
                self.assertBundle(
                    self.run_filter([path], use_base=True, event="pull_request"))

    def test_autofactory_runtime_prompts_still_select_autofactory(self):
        self.assertBundle(
            self.run_filter(["autofactory/autofactory/prompts/discovery.md"],
                            use_base=True, event="pull_request"),
            autofactory="true")

    def test_code_paths_still_select_their_bundles(self):
        cases = {
            "autofactory/autofactory/watch/x.py": dict(autofactory="true", syntax="true"),
            "tools/some-tool.py": dict(repo="true", autofactory="true", syntax="true"),
            "mods/foo/run.sh": dict(repo="true", syntax="true"),
            "benchmarking/profile.json": dict(repo="true", autofactory="true"),
            "recipes/ds4/arm.yaml": dict(repo="true", validate="true"),
            "plugins/aneda_runtime.py": dict(repo="true", validate="true", syntax="true"),
            "tests/fixtures/pin-drift-issue-1.md": dict(repo="true"),
            ".github/workflows/gate.yml": dict(repo="true"),
            ".github/scripts/sweep-marker.py": dict(repo="true", syntax="true"),
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertBundle(
                    self.run_filter([path], use_base=True, event="pull_request"), **expected)

    def test_an_autofactory_change_selects_autofactory_and_syntax(self):
        self.assertBundle(
            self.run_filter(["autofactory/autofactory/watch/x.py"],
                            use_base=True, event="pull_request"),
            autofactory="true", syntax="true")

    def test_a_recipe_selects_repo_and_validate(self):
        self.assertBundle(
            self.run_filter(["recipes/ds4/arm.yaml"], use_base=True, event="pull_request"),
            repo="true", validate="true")

    def test_a_plugin_selects_repo_validate_and_syntax(self):
        self.assertBundle(
            self.run_filter(["plugins/aneda_runtime.py"], use_base=True, event="pull_request"),
            repo="true", validate="true", syntax="true")

    def test_the_plugin_manifest_selects_repo(self):
        # plugin.toml is the managed-install manifest; tests/test_plugin_manifest.py
        # guards it, so a root-only edit must still run the repo bundle.
        self.assertBundle(
            self.run_filter(["plugin.toml"], use_base=True, event="pull_request"),
            repo="true")

    def test_a_pr_diff_scopes_to_its_base(self):
        flags = self.run_filter(["README.md"], base_files=["tools/base.py"],
                                use_base=True, event="pull_request")
        self.assertBundle(flags, docs="true")
        flags = self.run_filter(["recipes/ds4/arm.yaml"], base_files=["tools/base.py"],
                                use_base=True, event="pull_request")
        self.assertBundle(flags, repo="true", validate="true")

    def test_merge_group_and_branch_push_scope_to_their_base(self):
        for event, ref_type in (("merge_group", "branch"), ("push", "branch")):
            with self.subTest(event=event):
                flags = self.run_filter(["AGENTS.md"], base_files=["tools/base.py"],
                                        use_base=True, event=event, ref_type=ref_type)
                self.assertBundle(flags, docs="true")
                flags = self.run_filter(["autofactory/autofactory/watch/x.py"],
                                        base_files=["tools/base.py"],
                                        use_base=True, event=event, ref_type=ref_type)
                self.assertBundle(flags, autofactory="true", syntax="true")

    def test_workflow_dispatch_tag_push_and_missing_base_fall_back_to_every_path(self):
        files = ["README.md", "recipes/ds4/arm.yaml",
                 "autofactory/autofactory/watch/x.py", "plugins/aneda_runtime.py"]
        cases = (
            dict(event="workflow_dispatch", ref_type="branch"),
            dict(event="push", ref_type="tag", use_base=True),
            dict(event="push", ref_type="branch", base_sha="0" * 40),
            dict(event="pull_request", ref_type="branch", base_sha=""),
        )
        for kwargs in cases:
            with self.subTest(**kwargs):
                flags = self.run_filter(files, **kwargs)
                self.assertBundle(flags, repo="true", autofactory="true",
                                  validate="true", syntax="true", docs="true")

    def test_the_filter_never_pipes_into_grep_q(self):
        # merge-group run 48464237905: 1194 paths through `printf | grep -q` under
        # `pipefail` gave six "printf: Broken pipe" lines and autofactory/syntax were
        # silently unselected. A here-string has no writer to kill.
        body = run_body(_text(GATE), "Bundle selection")
        self.assertNotIn("| grep -Eq", body)
        self.assertIn('grep -Eq "$1" <<< "$changed"', body)


class Aggregator(unittest.TestCase):
    """The `gate` job's verdict, run for real: it is the only required check, so its
    honesty is behavioural, not textual. The first shipped version compared 1/0 flags
    against `true`, skipped every bundle and still went green; the non-boolean case
    below is that bug as a test."""

    def script(self) -> str:
        return run_body(_text(GATE), "Per-bundle verdict")

    def run_with(self, **flags) -> tuple[int, str]:
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("no bash on this host")
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SELECT": "success",
               "REPO": "false", "AUTO": "false", "VALIDATE": "false", "SYNTAX": "false",
               "DOCS": "false", "GUARDS_R": "success", "SYNTAX_R": "skipped",
               "DOCS_R": "skipped", "REPO_R": "skipped", "AUTO_R": "skipped",
               "VALIDATE_R": "skipped"}
        env.update(flags)
        out = subprocess.run([bash, "-c", self.script()], env=env,
                             capture_output=True, text=True)
        return out.returncode, out.stdout + out.stderr

    def test_a_filtered_bundle_passes_with_its_reason(self):
        rc, printed = self.run_with()
        self.assertEqual(rc, 0, printed)
        self.assertIn("bundle repo: not selected by the path filter", printed)
        self.assertIn("bundle docs: not selected by the path filter", printed)

    def test_a_selected_bundle_that_did_not_run_is_fatal(self):
        rc, printed = self.run_with(REPO="true", REPO_R="skipped")
        self.assertNotEqual(rc, 0, printed)
        self.assertIn("bundle repo was selected for these changes but ended 'skipped'", printed)

    def test_a_selected_bundle_that_passed_is_green(self):
        rc, printed = self.run_with(REPO="true", REPO_R="success")
        self.assertEqual(rc, 0, printed)
        self.assertIn("bundle repo: ran (result=success)", printed)

    def test_a_selected_docs_bundle_is_gated_and_fatal_when_not_run(self):
        rc, printed = self.run_with(DOCS="true", DOCS_R="success")
        self.assertEqual(rc, 0, printed)
        self.assertIn("bundle docs: ran (result=success)", printed)
        rc, printed = self.run_with(DOCS="true", DOCS_R="skipped")
        self.assertNotEqual(rc, 0, printed)
        self.assertIn("bundle docs was selected for these changes but ended 'skipped'", printed)

    def test_a_non_boolean_flag_is_fatal(self):
        for flag in ("REPO", "DOCS"):
            with self.subTest(flag=flag):
                rc, printed = self.run_with(**{flag: "1"})
                self.assertNotEqual(rc, 0, printed)
                self.assertIn("not 'true' or 'false'", printed)

    def test_a_failed_selection_is_fatal(self):
        rc, printed = self.run_with(SELECT="failure")
        self.assertNotEqual(rc, 0, printed)
        self.assertIn("no bundle can be proven to have run", printed)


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

    def test_rapid_edits_queue_instead_of_cancelling_the_required_check(self):
        self.assertEqual(pr_body_concurrency_findings(self.text), [])
        # Mutation control: either half dropped is found by the same guard.
        self.assertTrue(pr_body_concurrency_findings(
            self.text.replace("cancel-in-progress: false", "cancel-in-progress: true")))
        self.assertTrue(pr_body_concurrency_findings(
            self.text.replace("group: pr-body-${{ github.event.pull_request.number }}",
                              "group: pr-body")))

    def test_a_required_check_never_cancels_a_per_pr_run(self):
        for name in REQUIRED_CHECK_WORKFLOWS:
            self.assertEqual(required_check_cancel_findings(_text(WORKFLOWS / name), name), [],
                             name)

    def test_reintroducing_the_cancel_flag_is_caught(self):
        text = _text(PR_BODY)
        self.assertEqual(required_check_cancel_findings(text, PR_BODY.name), [])
        broken = text.replace("cancel-in-progress: false", "cancel-in-progress: true")
        self.assertNotEqual(broken, text, "the mutation must change the text")
        self.assertTrue(required_check_cancel_findings(broken, PR_BODY.name),
                        "a required check that cancels its per-PR run must fail the guard")
        # The same flag injected into the gate's (absent) concurrency block must fail too.
        gate = _text(GATE).replace(
            "jobs:\n",
            "concurrency:\n  group: gate-${{ github.event.pull_request.number }}\n"
            "  cancel-in-progress: true\njobs:\n", 1)
        self.assertTrue(required_check_cancel_findings(gate, GATE.name),
                        "the guard must not depend on pr-body.yml alone")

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
        self.assertIn("Pin refresh sweep clean", self.text)
        self.assertIn("gh issue edit", self.text, "must update the open issue, not add one a day")

    def _run_issue_step(self, code, existing):
        body = run_body(self.text, "Open or update the pin-drift issue").replace(
            "${{ steps.sweep.outputs.code }}", str(code))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            state.mkdir()
            if existing is not None:
                (state / "number").write_text(f"{existing}\n")
            (root / "sweep.md").write_text(
                "# Pin refresh sweep — 2026-12-16T17:17:47Z\n\nclean report\n")
            gh = root / "gh"
            gh.write_text(FAKE_GH)
            gh.chmod(0o755)
            env = dict(
                os.environ,
                PATH=f"{root}:{os.environ.get('PATH', '')}",
                FAKE_GH_STATE=str(state),
                GITHUB_REPOSITORY="littlecedar/sparkrun-recipe-registry",
                GITHUB_SERVER_URL="https://github.com",
                GITHUB_RUN_ID="49857063814",
            )
            out = subprocess.run(
                ["bash", "-e", "-c", body], cwd=root, env=env,
                capture_output=True, text=True,
            )
            self.assertEqual(out.returncode, 0, out.stderr)
            return (
                (state / "log").read_text().splitlines(),
                (state / "title").read_text(),
                (state / "body.md").read_text(),
            )

    def test_the_issue_body_tracks_clean_drift_and_broken_runs(self):
        for code, expected_title, existing, creates in (
            (0, "Pin refresh sweep clean", None, True),
            (0, "Pin refresh sweep clean", 7, False),
            (1, "Pin drift found by refresh-sweep", 7, False),
            (2, "Refresh sweep could not run", 7, False),
        ):
            with self.subTest(code=code, existing=existing):
                log, title, body = self._run_issue_step(code, existing)
                self.assertEqual(title, expected_title)
                self.assertTrue(body.startswith(
                    f"Sweep exit code: `{code}` (0 clean, 1 drift, 2 could not run)\n"))
                self.assertIn(
                    "Run: https://github.com/littlecedar/sparkrun-recipe-registry/"
                    "actions/runs/49857063814", body)
                self.assertIn("clean report", body)
                self.assertEqual(
                    any(line.startswith("issue create") for line in log), creates)
                if existing is not None:
                    self.assertTrue(any(
                        line.startswith(f"issue edit {existing} --title")
                        for line in log), log)
                if code == 2:
                    self.assertTrue(any(line.endswith("--add-label sweep-broken")
                                        for line in log), log)
                else:
                    self.assertTrue(any(line.endswith("--remove-label sweep-broken")
                                        for line in log), log)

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
                           "build_inputs": 13, "accepted": 8, "report_only": 0},
            }), encoding="utf-8")
            out = subprocess.run([sys.executable, "-B", str(MARKER_SCRIPT), str(report)],
                                 capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertTrue(
                out.stdout.startswith("pin-drift: 12 gating rows (8 accepted, 0 report-only) | exit 1 |"),
                out.stdout,
            )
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
        self.build = _text(BUILD)
        start = self.text.index("  report:")
        end = self.text.index("  changes:")
        self.report = self.text[start:end]

    def test_report_never_fails_and_never_builds(self):
        self.assertIn(RUNNER, self.report)
        self.assertNotIn("ubuntu-", self.report)
        self.assertIn(".github/scripts/llamacpp-engine-report.py", self.report)
        self.assertNotIn("docker build", self.report)

    def test_arm64_build_stays_hosted_and_the_rest_use_the_runner(self):
        self.assertIn("runs-on: ubuntu-24.04-arm", self.build,
                      "an amd64 runner cannot build the arm64 image without QEMU")
        self.assertEqual(runs_on_findings(self.build, "llamacpp-build.yml"), [])
        self.assertEqual(runs_on_findings(self.text, "llamacpp-engine"), [])
        self.assertIn("amd64", self.build, "the exception must say why it is one")
        self.assertEqual(build_trigger_findings(self.text), [])
        self.assertEqual(changes_gate_findings(self.text), [])
        self.assertIn("no GPU is needed", self.text,
                      "the header must say why a GPU-less hosted runner can build this")
        self.assertIn("cuobjdump", self.text, "the arch gate is cuobjdump on the binary")
        self.assertIn("--build-arg LLAMA_REF=", self.build)
        self.assertIn("recipes/explore/Dockerfile.llamacpp-upstream", self.text)
        self.assertIn("GITHUB_STEP_SUMMARY", self.build, "the digest must land in the run summary")
        self.assertIn("cancel-in-progress: false", self.build,
                      "a second build of the same tag queues; it must not cancel a push")
        legs = build_jobs(self.text)
        self.assertEqual([leg["job"] for leg in legs], ["upstream", "kolibri1", "decision2"])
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
            {"ghcr.io/littlecedar/littlecedar-llamacpp"},
            "every tag must land in the one already-public package",
        )

    def test_each_build_job_is_gated_by_its_own_changed_paths(self):
        filters = declared_filters(self.text)
        shared = filters["SHARED_PATHS"]
        for needle in (".github/workflows/llamacpp-engine.yml",
                       ".github/workflows/llamacpp-build.yml",
                       ".github/scripts/llamacpp-changes.py"):
            self.assertIn(needle, shared, f"a change to {needle} must rebuild every leg")
        for leg in build_jobs(self.text):
            key = leg["job"].upper()
            self.assertIn(leg["dockerfile"], filters[f"{key}_PATHS"],
                          f"build-{leg['job']} does not declare its Dockerfile")
            self.assertTrue(filters[f"{key}_TAG"],
                            f"build-{leg['job']} does not declare its consuming tag")

    def test_a_diff_outside_every_filter_builds_nothing(self):
        outputs = run_changes_filter(declared_filters(self.text),
                                     ["README.md", "recipes/media/example.yaml"])
        self.assertEqual(outputs, {"upstream": "false", "kolibri1": "false",
                                   "decision2": "false"})

    def test_each_dockerfile_builds_only_its_leg(self):
        filters = declared_filters(self.text)
        for leg in build_jobs(self.text):
            self.assertEqual(run_changes_filter(filters, [leg["dockerfile"]]),
                             {name: ("true" if name == leg["job"] else "false")
                              for name in ("upstream", "kolibri1", "decision2")})

    def test_a_shared_change_builds_all_three(self):
        filters = declared_filters(self.text)
        for path in (".github/workflows/llamacpp-engine.yml",
                     ".github/workflows/llamacpp-build.yml",
                     ".github/scripts/llamacpp-changes.py"):
            self.assertEqual(set(run_changes_filter(filters, [path]).values()), {"true"}, path)

    def test_a_recipe_naming_the_tag_builds_its_leg(self):
        filters = declared_filters(self.text)
        self.assertEqual(
            run_changes_filter(filters, ["recipes/hy/hy-mt3-30b-a3b-q4km-llamacpp.yaml"]),
            {"upstream": "true", "kolibri1": "false", "decision2": "false"})
        self.assertEqual(
            run_changes_filter(filters, ["recipes/decision/sol-2b-decision2-gguf-llamacpp.yaml"]),
            {"upstream": "false", "kolibri1": "false", "decision2": "true"})

    def test_dropping_a_filter_stops_the_build_it_covers(self):
        # Mutation control: the Dockerfile change builds the upstream leg only because that path
        # is declared; remove the declaration and the same diff buys no build.
        filters = declared_filters(self.text)
        dockerfile = "recipes/explore/Dockerfile.llamacpp-upstream"
        self.assertEqual(run_changes_filter(filters, [dockerfile])["upstream"], "true")
        mutated = dict(filters)
        mutated["UPSTREAM_PATHS"] = [p for p in filters["UPSTREAM_PATHS"] if p != dockerfile]
        self.assertEqual(run_changes_filter(mutated, [dockerfile])["upstream"], "false")

    def test_removing_a_jobs_gate_would_run_unrelated_builds(self):
        # The gate is load-bearing in the other direction: an unconditional `if:` makes every
        # unrelated push buy all three builds, and the guard names the unfiltered job.
        self.assertEqual(changes_gate_findings(self.text), [])
        broken = self.text.replace(
            "    if: needs.changes.outputs.upstream == 'true'",
            "    if: github.event_name == 'push'")
        self.assertNotEqual(broken, self.text, "the mutation must change the text")
        self.assertTrue(any("build-upstream is not gated" in finding
                            for finding in changes_gate_findings(broken)),
                        changes_gate_findings(broken))

    def test_build_prunes_disk_and_refuses_under_the_floor(self):
        # A hosted arm64 runner has ~14 GB free on `/`; the CUDA devel stage plus the compile is
        # over that, so the job fails loudly before `docker build` rather than mid-link.
        self.assertEqual(disk_floor_findings(self.build), [])
        self.assertLess(self.build.index("df -h /"),
                        self.build.index("name: Build and push the pinned llama.cpp image"),
                        "the preflight must run before the build step, not after it")
        self.assertLess(self.build.index("name: Check the build ref"),
                        self.build.index("name: Build and push the pinned llama.cpp image"),
                        "the ref check must run before the build step, not after it")

    def test_build_pushes_to_ghcr_on_the_runs_own_token(self):
        self.assertEqual(push_findings(self.build, self.text), [])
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
    def test_agents_documents_the_ci_workflows(self):
        agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8").lower()
        self.assertNotIn("no `.github/`", agents)
        self.assertNotIn("no ci, no pre-commit", agents)
        for workflow in ("gate.yml", "refresh-sweep.yml", "llamacpp-engine.yml"):
            self.assertIn(workflow, agents, workflow)
        self.assertIn("llamacpp-build.yml", agents,
                      "the called build workflow must be named where the engine workflow is")


class RunnerDefinition(unittest.TestCase):
    """One runner definition, one place to change the host, no silent hosted job."""

    def test_every_job_in_every_workflow_resolves_through_runner_labels(self):
        for path in sorted(WORKFLOWS.glob("*.yml")):
            self.assertEqual(runs_on_findings(_text(path), path.name), [], path.name)

    def test_hosted_labels_are_only_the_documented_exceptions(self):
        literal = {}
        for path in sorted(WORKFLOWS.glob("*.yml")):
            text = _text(path)
            for job, body in job_blocks(text).items():
                match = re.search(r"(?m)^    runs-on:[ \t]*(.+?)[ \t]*$", body)
                if match and match.group(1) != RUNNER:
                    literal[f"{path.name}:{job}"] = match.group(1)
        self.assertEqual(set(literal), set(HOSTED_EXCEPTIONS),
                         "a hosted label must be a documented exception, and no exception may be "
                         "stale")
        self.assertEqual(set(literal.values()), {"ubuntu-24.04-arm"},
                         "the arm64 build is the only hosted job")


    def test_a_hosted_label_outside_the_exception_list_is_caught(self):
        text = _text(GATE)
        body = job_block(text, "gate")
        broken = text.replace(body, body.replace(RUNNER, "ubuntu-latest"))
        self.assertNotEqual(broken, text, "the mutation must change the text")
        self.assertTrue(any("gate:gate keeps a literal" in finding
                            for finding in runs_on_findings(broken, "gate")),
                        runs_on_findings(broken, "gate"))
        self.assertEqual(
            runs_on_findings(broken, "gate", {"gate:gate": "documented exception"}), [],
            "a documented exception is the only way a hosted label passes")

    def test_a_job_without_a_runner_is_caught(self):
        text = _text(GATE)
        body = job_block(text, "gate")
        broken = text.replace(body, body.replace("    runs-on: " + RUNNER + "\n", "", 1))
        self.assertNotEqual(broken, text, "the mutation must remove the runs-on line")
        self.assertTrue(any("gate:gate has no runs-on" in finding
                            for finding in runs_on_findings(broken, "gate")),
                        runs_on_findings(broken, "gate"))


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

    def test_a_literal_runner_label_is_caught(self):
        text = _text(GATE)
        self.assertEqual(runs_on_findings(text, "gate"), [])
        broken = text.replace(RUNNER, "ubuntu-latest")
        self.assertNotEqual(broken, text, "the mutation must change the text")
        self.assertTrue(runs_on_findings(broken, "gate"),
                        "a job that names a host instead of RUNNER_LABELS must fail")
        # Dropping the documented arm64 exception must also fail.
        self.assertTrue(runs_on_findings(_text(BUILD), "llamacpp-build", {}),
                        "the arm64 build needs its exception to stay hosted")

    def test_a_missing_build_input_push_trigger_is_caught(self):
        text = _text(LLAMA)
        self.assertEqual(build_trigger_findings(text), [])
        broken = text.replace("  push:\n", "  pull_request:\n", 1)
        self.assertNotEqual(broken, text, "the mutation must change the text")
        self.assertTrue(build_trigger_findings(broken),
                        "a push that changes a Dockerfile must rebuild without a human dispatch")

    def test_a_docker_hub_push_is_caught(self):
        text = _text(LLAMA)
        build = _text(BUILD)
        self.assertEqual(push_findings(build, text), [])
        broken_build = (build.replace('IMAGE="ghcr.io/littlecedar/littlecedar-llamacpp:upstream-$SHORT-$BUILD_DATE"',
                                      'IMAGE="littlecedar/dgx-spark-llama-cpp:upstream-$SHORT-$BUILD_DATE"')
                             .replace('echo "$GITHUB_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR"',
                                      'echo "$DOCKERHUB_TOKEN" | docker login -u "$DOCKERHUB_USERNAME"')
                             .replace("GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}",
                                      "DOCKERHUB_TOKEN: ${{ secrets.DOCKERHUB_TOKEN }}"))
        broken_engine = text.replace("  packages: write", "")
        self.assertEqual(len(push_findings(broken_build, broken_engine)), 5,
                         "the pre-GHCR push shape must trip every needle")
        # The fork legs' literal refs are provenance anchors: drifting one from its Dockerfile's
        # ARG default would publish an image whose tag names the wrong commit.
        self.assertEqual(fork_ref_drift_findings(text), [])
        drifted = text.replace("68fa28b564f09a2bfa4ee590da35b6f55defae59", "0" * 40, 1)
        self.assertNotEqual(drifted, text, "the mutation must change the text")
        self.assertTrue(fork_ref_drift_findings(drifted),
                        "a fork leg ref that no longer matches its Dockerfile must be caught")

    def test_disk_preflight_without_the_refusal_is_caught(self):
        text = _text(BUILD)
        self.assertEqual(disk_floor_findings(text), [])
        self.assertTrue(disk_floor_findings(text.replace('if [ "$FREE_GB" -lt 20 ]; then', "")),
                        "a preflight that never refuses a nearly-full disk must be caught")
        self.assertTrue(disk_floor_findings(text.replace("/opt/hostedtoolcache", "")),
                        "a preflight missing a prune path must be caught")


if __name__ == "__main__":
    unittest.main()

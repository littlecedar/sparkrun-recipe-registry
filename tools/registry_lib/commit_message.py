# SPDX-License-Identifier: AGPL-3.0-or-later
"""Commit subjects/bodies and PR bodies in the shape AGENTS.md §Git documents.

Why a module instead of strings at each call site: three factory stages compose one, and a
message is only compliant if the same rules the human hook enforces are met -- subject length,
imperative capitalization, no Conventional Commits prefix, a blank separator, 72-column body,
and a PR body with every template section. The shape lives here, the hook
(`.githooks/commit-msg`) stays the one implementation of the subject rule, and
``validate_message`` runs that hook on a composed message before git sees it.

The PR body is checked in CI by ``tools/check-pr-body.py``; the builders here fill the same
``##`` headings, and ``tests/test_commit_message.py`` proves every emitted body passes it.
"""

from __future__ import annotations

import subprocess
import tempfile
import textwrap
from pathlib import Path

#: Under the hook's 72-column ceiling with room for an em dash (three bytes in awk's count).
BODY_WIDTH = 68
SUBJECT_MAX = 100

_WORKSPACE = Path(__file__).with_name("workspace.py")
_CHECKLIST = {
    "tests": "I ran the tests that cover this change (named in Verification), "
             "or said there why none apply",
    "push_gate": "`uv run python -B tools/push-gate.py` is green, or Verification says why "
                 "it could not run",
    "docs": "docs updated if behaviour changed",
}


def _cite(function: str) -> str:
    """`autofactory/autofactory/workspace.py:<line>` for a def, derived so it cannot drift."""
    try:
        for number, line in enumerate(_WORKSPACE.read_text(encoding="utf-8").splitlines(), 1):
            if line.strip().startswith(f"def {function}("):
                return f"autofactory/autofactory/workspace.py:{number}"
    except OSError:
        pass
    return "autofactory/autofactory/workspace.py"


def subject_line(text: str, limit: int = SUBJECT_MAX) -> str:
    """One line, whitespace collapsed, cut at a word boundary under the ceiling."""
    line = " ".join(str(text).split()).rstrip(" .,;:")
    if len(line) <= limit:
        return line
    cut = line[:limit].rsplit(" ", 1)[0].rstrip(" .,;:")
    return cut or line[:limit]


def _wrap(text: str) -> str:
    # Never split a hyphenated word: backticked paths, served ids and package
    # names are one token to a reader, and a broken one is a wrong token. Fall
    # back when keeping it whole would break the hook's 72-column rule.
    prose = " ".join(str(text).split())
    wrapped = textwrap.fill(prose, BODY_WIDTH, break_on_hyphens=False)
    if any(len(line) > BODY_WIDTH for line in wrapped.splitlines()):
        return textwrap.fill(prose, BODY_WIDTH)
    return wrapped


def commit_message(subject: str, *paragraphs: str) -> str:
    """Subject, one blank line, wrapped prose; no trailers."""
    prose = "\n\n".join(_wrap(p) for p in paragraphs if p.strip())
    line = subject_line(subject)
    return f"{line}\n\n{prose}\n" if prose else f"{line}\n"


def validate_message(message: str, hook: Path) -> str:
    """Run the repository's own commit-msg hook; '' when it passes or is absent."""
    if not hook.is_file():
        return ""
    with tempfile.NamedTemporaryFile("w", suffix=".msg", delete=False, encoding="utf-8") as fh:
        fh.write(message)
        path = fh.name
    try:
        proc = subprocess.run(["sh", str(hook), path], capture_output=True, text=True)
    finally:
        Path(path).unlink(missing_ok=True)
    if proc.returncode == 0:
        return ""
    return (proc.stderr or proc.stdout).strip() or f"{hook} rejected the message (rc={proc.returncode})"


def checklist(*, tests: bool, push_gate: bool, docs: bool) -> str:
    ticks = {"tests": tests, "push_gate": push_gate, "docs": docs}
    return "\n".join(
        f"- [{'x' if ticks.get(name) else ' '}] {text}" for name, text in _CHECKLIST.items()
    )


def pr_body(
    *,
    what_why: str,
    mechanism: str,
    verification: str,
    risk: str,
    not_covered: str,
    checklist: str,
) -> str:
    """The `.github/pull_request_template.md` headings, filled."""
    sections = (
        ("What and why", what_why),
        ("Mechanism", mechanism),
        ("Verification", verification),
        ("Risk and rollback", risk),
        ("Not covered", not_covered),
        ("Checklist", checklist),
    )
    return "\n\n".join(
        f"## {name}\n\n{body.strip()}" if name == "Checklist" else f"## {name}\n\n{_wrap(body)}"
        for name, body in sections
    ).rstrip() + "\n"


def authoring_commit(
    *,
    item_id: str,
    recipe_path: str,
    title: str,
    validation: str,
    mod_paths: tuple[str, ...] = (),
    dockerfile_path: str = "",
    evidence: str = "",
) -> str:
    """The pre-production commit: the arm, its mods, and the validation that passed."""
    changed = [f"`{recipe_path}`", *(f"`{p}`" for p in mod_paths)]
    if dockerfile_path:
        changed.append(f"`{dockerfile_path}`")
    return commit_message(
        f"Author {recipe_path}",
        f"`{item_id}` ({title}) has no repository arm, so the item cannot be booted from "
        f"this registry.",
        f"Mechanism: the arm is authored from the item spec and gated by "
        f"`{_cite('validate_artifacts')}` -- spec match, `sparkrun recipe validate --json`, "
        f"`run -n` render, `bash -n`, `py_compile` and the tracked-text hygiene scan.",
        "Changed: " + ", ".join(changed) + ".",
        f"Verified: {validation}",
        "Not verified: nothing boots the arm in this stage; the performance receipt is what "
        "proves the serve and its numbers.",
        f"Evidence: item `{item_id}`" + (f", {evidence}" if evidence else "") + ".",
    )


def pin_commit(
    *,
    recipe_path: str,
    package: str,
    tag: str,
    digest: str,
    base: str = "",
) -> str:
    """The container-build pin: a tag replaced by the registry digest it resolved to."""
    return commit_message(
        f"Pin {package}:{tag}@{digest[:19]}",
        f"The `{recipe_path}` arm named `{package}:{tag}`, so the served image could move "
        f"under an unchanged commit; the registry digest is the only stable pin.",
        "Mechanism: `autofactory/autofactory/containerbuild.py` rewrites the recipe's "
        f"`container:` reference to `{package}:{tag}@{digest}`, then "
        f"`{_cite('commit_and_push')}` commits it on the item's branch.",
        "Verified: the image is pushed under that digest, made public, and the anonymous "
        "pull probe (`docker manifest inspect` under an empty `DOCKER_CONFIG`) passed on the "
        "build node.",
        "Not verified: no engine boot in this stage; the arm's receipt is what proves the "
        "serve the pin feeds.",
        f"Evidence: digest `{digest}`" + (f", base `{base}`" if base else "") + ".",
    )


def inclusion_commit(
    *,
    decision: str,
    artifact: str,
    lane: str,
    item_id: str,
    summary: str,
    supersedes: dict[str, str] | None = None,
) -> str:
    action = (
        f"Ship {artifact} to {lane} README"
        if decision == "ship"
        else f"Retire {artifact} to attic/{lane}"
    )
    replaced = (
        f"Supersedes `{supersedes['recipe_path']}` (served "
        f"`{supersedes['served_model_name']}`): {supersedes.get('why') or 'replaced by this arm'}."
        if supersedes
        else ""
    )
    attic_lane = Path(str((supersedes or {}).get("recipe_path") or "")).parent.name
    swap = (
        f" The supersede ship also moves the replaced recipe to `attic/{attic_lane}/` "
        "with a manifest entry naming the removed and kept artifacts."
        if supersedes and decision == "ship"
        else ""
    )
    return commit_message(
        action,
        f"`{item_id}` was assessed `{decision}` for the `{lane}` lane: {summary}",
        *([replaced] if replaced else []),
        "Mechanism: `autofactory/autofactory/pipeline/inclusion.py` writes the index row and "
        "the lane footnote (ship), or moves the recipe under `attic/<lane>/` with its manifest "
        "entry and removes its root `README.md` row/footnote/links (retire); the ship_or_retire "
        f"gate is approved before this commit exists.{swap}",
        "Verified: `scan_text_hygiene` found no address or hostname literal in any touched "
        "tracked file.",
        "Not verified: no engine boot; this stage records where the arm lives, not what it "
        "measures.",
    )


def inclusion_pr_body(
    *,
    item_id: str,
    decision: str,
    lane: str,
    summary: str,
    touched: list[str] | tuple[str, ...],
    evidence: str = "",
    supersedes: dict[str, str] | None = None,
) -> str:
    files = ", ".join(f"`{path}`" for path in touched) or "no tracked file"
    replaced = (
        f" It supersedes `{supersedes['recipe_path']}` (served "
        f"`{supersedes['served_model_name']}`): {supersedes.get('why') or 'replaced by this arm'}."
        if supersedes
        else ""
    )
    attic_lane = Path(str((supersedes or {}).get("recipe_path") or "")).parent.name
    swap = (
        f" The replaced recipe moves to `attic/{attic_lane}/` with its manifest entry in the "
        "same commit, and its unreferenced artifacts are removed there."
        if supersedes and decision == "ship"
        else ""
    )
    return pr_body(
        what_why=f"`{item_id}` is `{decision}`ed for the `{lane}` lane: {summary} The "
                 f"ship_or_retire gate was approved before this PR opened.{replaced}",
        mechanism="`autofactory/autofactory/pipeline/inclusion.py` inserts the index row in "
                  "`README.md` and the footnote in the lane README (ship), or moves the recipe "
                  f"to `attic/{lane}/` with its manifest entry and removes its root `README.md` "
                  f"row/footnote/links (retire). Touched: {files}.{swap}",
        verification="`scan_text_hygiene` ran over every touched tracked file and found no "
                     "address or hostname literal. The repository gate and `tools/push-gate.py` "
                     "run on the workstation checkout, not in this isolated factory clone; CI "
                     "runs the repo gate on this PR.",
        risk="Revert the merge commit. Nothing outside the README index consumes the new row, "
             "and a retirement is a directory move plus one manifest entry.",
        not_covered="No engine boot: the arm's measured receipt carries the serve and its "
                    "numbers, and this stage only records where the arm lives.",
        checklist=checklist(tests=False, push_gate=True, docs=True),
    )


def support_commit(
    *,
    item_id: str,
    summary: str,
    paths: list[str] | tuple[str, ...],
    validation: str,
    evidence: str = "",
) -> str:
    files = ", ".join(f"`{path}`" for path in paths)
    return commit_message(
        f"Support {item_id}: {summary}",
        f"`{item_id}` asks for a repository change and the tree did not carry it: {summary}",
        f"Mechanism: `{_cite('validate_artifacts')}` gated the authored files after the turn "
        f"changed {files}.",
        f"Verified: {validation}",
        "Not verified: the boot or measurement the request asked about is not repeated here; "
        "its receipt is the evidence for that claim.",
        f"Evidence: item `{item_id}`" + (f", {evidence}" if evidence else "") + ".",
    )


def support_pr_body(
    *,
    item_id: str,
    summary: str,
    paths: list[str] | tuple[str, ...],
    validation: str,
    evidence: str = "",
) -> str:
    files = "\n".join(f"- `{path}`" for path in paths) or "- no tracked file"
    return pr_body(
        what_why=f"`{item_id}` asks for a repository change and the tree did not carry it: "
                 f"{summary}\n\nChanged files:\n\n{files}",
        mechanism="The support authoring stage ran the turn, then "
                  f"`{_cite('validate_artifacts')}` gated the result before this branch was "
                  "pushed and the PR opened.",
        verification=f"{validation} The repository suite and `tools/push-gate.py` run on the "
                     "workstation checkout, not in this isolated factory clone; CI runs the "
                     "repo gate on this PR.",
        risk="Revert the merge commit; the branch changes only the files listed above.",
        not_covered="No boot or measurement is repeated in this stage; the receipt named in "
                    "Verification is the evidence for the claim the request made.",
        checklist=checklist(tests=False, push_gate=True, docs=True),
    )

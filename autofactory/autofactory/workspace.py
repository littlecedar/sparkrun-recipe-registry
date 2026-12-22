"""Isolated disposable git clone manager, local pre-PR validators, and GitHub PR publisher.

All workspace mutations run inside ``<state_dir>/workspaces/<item-id>-<run-id>``
created via ``git clone --no-hardlinks`` (NEVER ``git worktree add`` and NEVER
touching the operator's primary repository checkout).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import py_compile
import re
import shutil
import subprocess
from typing import Any

from autofactory.commit_message import validate_message
from autofactory.executor import parse_recipe_meta


# Regexes constructed without embedding forbidden RFC1918/hostname literals in tracked code.
_RFC1918_RE = re.compile(
    r"(?<![0-9.])("
    r"10(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}|"
    r"192\.168(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){2}|"
    r"172\.(?:1[6-9]|2\d|3[01])(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){2}"
    r")(?![0-9.])"
)
_FORBIDDEN_HOST_RE = re.compile(r"\b" + "spark" + r"-(?:head|0[1-9])\b", re.IGNORECASE)
_BRITISH_LICENSE_RE = re.compile(r"\blicen" + r"ces?\b", re.IGNORECASE)


_VLLM_SERVE_RE = re.compile(r"\bvllm\s+serve\b")
_TOOL_CALL_PARSER_RE = re.compile(r"--tool-call-parser\s+(\S+)")
# Indent-0 anchors: a nested ``model_revision`` (metadata/defaults) is a lane
# mirror, not the served pin.
_MODEL_LINE_RE = re.compile(r"^model\s*:")
_MODEL_REVISION_LINE_RE = re.compile(r"^model_revision\s*:")

# The Hub prints this advisory on stderr for every unauthenticated metadata lookup,
# including a dry run that renders fine; a real failure's message follows it.
_HF_UNAUTH_WARNING = "Warning: You are sending unauthenticated requests to the HF Hub"


def ensure_engine_tool_choice_flags(recipe_text: str, parser: str) -> str:
    """Append the vLLM auto-tool-choice flags to a folded ``command:`` block.

    A checkpoint whose chat template emits tool calls serves ``tool_choice: auto``
    only when the engine was started with a parser; the turn should not have to
    remember it. Idempotent, and a no-op for recipes that already carry a parser
    or do not call ``vllm serve``.
    """
    parser = parser.strip()
    if not parser or "--tool-call-parser" in recipe_text or not _VLLM_SERVE_RE.search(recipe_text):
        return recipe_text
    lines = recipe_text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip().startswith("command:")), None)
    if start is None or lines[start].strip().partition(":")[2].strip() not in {"", ">", ">-", "|", "|-"}:
        return recipe_text
    end = start + 1
    indent = ""
    while end < len(lines) and (not lines[end].strip() or lines[end].startswith((" ", "\t"))):
        if lines[end].strip():
            indent = lines[end][: len(lines[end]) - len(lines[end].lstrip())]
        end += 1
    if not indent:
        return recipe_text
    insert_at = end
    while insert_at > start + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(
        insert_at, f"{indent}--enable-auto-tool-choice --tool-call-parser {parser}"
    )
    return "\n".join(lines) + ("\n" if recipe_text.endswith("\n") else "")


def recipe_serves_vllm(recipe_text: str) -> bool:
    """True when the folded ``command:`` block launches ``vllm serve``."""
    return bool(_VLLM_SERVE_RE.search(recipe_text))


def ensure_model_revision(recipe_text: str, expected: str) -> str:
    """Write the item's authoritative revision into the top-level ``model_revision:``.

    An authored recipe can transcribe the checkpoint SHA wrong (a dropped
    character), which the deterministic spec check rejects even though the turn
    had no way to learn the right value. Only indent-0 keys are rewritten: a
    nested ``model_revision`` under ``metadata:``/``defaults:`` stays as authored.
    Idempotent, and a no-op when ``expected`` is empty or the recipe has neither
    a top-level ``model_revision:`` nor a top-level ``model:`` line to anchor an
    insertion.
    """
    expected = expected.strip()
    if not expected or not recipe_text:
        return recipe_text
    lines = recipe_text.splitlines()
    eol = "\n" if recipe_text.endswith("\n") else ""
    for index, line in enumerate(lines):
        if _MODEL_REVISION_LINE_RE.match(line):
            if line.partition(":")[2].strip().strip("'\"") == expected:
                return recipe_text
            lines[index] = f"model_revision: {expected}"
            return "\n".join(lines) + eol
    for index, line in enumerate(lines):
        if _MODEL_LINE_RE.match(line):
            lines.insert(index + 1, f"model_revision: {expected}")
            return "\n".join(lines) + eol
    return recipe_text


class WorkspaceError(Exception):
    """Raised on clone, validation, git push, or PR publication failure."""


@dataclass(frozen=True)
class ValidationFinding:
    severity: str  # "error" | "warning" | "suggestion"
    code: str
    summary: str
    fix: str = ""
    path: str = ""
    line: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "code": self.code,
            "summary": self.summary,
            "fix": self.fix,
            "path": self.path,
            "line": self.line,
        }


@dataclass(frozen=True)
class WorkspaceValidationResult:
    ok: bool
    recipe_path: str
    errors: tuple[ValidationFinding, ...] = ()
    warnings: tuple[ValidationFinding, ...] = ()
    suggestions: tuple[ValidationFinding, ...] = ()
    rendered_command: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "recipe_path": self.recipe_path,
            "errors": [f.to_dict() for f in self.errors],
            "warnings": [f.to_dict() for f in self.warnings],
            "suggestions": [f.to_dict() for f in self.suggestions],
            "rendered_command": self.rendered_command,
        }

    def error_signature(self) -> str:
        """Stable normalized signature for retry/identical-error-streak detection."""
        parts = sorted(f"{e.code}:{e.path}:{e.summary[:80]}" for e in self.errors)
        return "|".join(parts) if parts else "ok"


@dataclass(frozen=True)
class PublishedPR:
    branch: str
    commit_sha: str
    pr_url: str
    created: bool
    title: str = ""
    state: str = ""
    merged_at: str = ""
    closed_at: str = ""


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def scan_text_hygiene(rel_path: str, text: str) -> list[ValidationFinding]:
    """Check tracked text for RFC1918 literals, forbidden hostnames, and British spelling."""
    findings: list[ValidationFinding] = []
    for m in _RFC1918_RE.finditer(text):
        findings.append(
            ValidationFinding(
                severity="error",
                code="tracked-rfc1918-ip",
                summary=f"forbidden private IP literal {m.group(0)!r} in {rel_path}",
                fix="remove internal IP literals; keep cluster addresses in untracked fleet.toml",
                path=rel_path,
                line=_line_of(text, m.start()),
            )
        )
    for m in _FORBIDDEN_HOST_RE.finditer(text):
        findings.append(
            ValidationFinding(
                severity="error",
                code="tracked-cluster-hostname",
                summary=f"forbidden cluster hostname {m.group(0)!r} in {rel_path}",
                fix="use neutral node IDs or placeholder variables instead of cluster hostnames",
                path=rel_path,
                line=_line_of(text, m.start()),
            )
        )
    for m in _BRITISH_LICENSE_RE.finditer(text):
        findings.append(
            ValidationFinding(
                severity="error",
                code="british-spelling",
                summary=f"non-American spelling {m.group(0)!r} in {rel_path}",
                fix="use American English ('license' / 'licenses')",
                path=rel_path,
                line=_line_of(text, m.start()),
            )
        )
    return findings


# Guards whose failure has exactly one deterministic correction. Anything else
# is a real finding the retry turn must read and fix itself.
MECHANICAL_GUARD_CODES = frozenset({"british-spelling"})


def _american_license(word: str) -> str:
    fixed = "licenses" if word.lower().endswith("s") else "license"
    if word.isupper():
        return fixed.upper()
    if word[:1].isupper():
        return fixed.capitalize()
    return fixed


def autofix_mechanical_findings(
    root: Path,
    findings: tuple[ValidationFinding, ...] | list[ValidationFinding],
    authored_paths: list[str] | tuple[str, ...],
) -> list[dict[str, Any]]:
    """Apply the guard's own suggestion in authored files; return the file:line list."""
    authored = {str(p).strip() for p in authored_paths}
    targets = sorted(
        {
            f.path
            for f in findings
            if f.code in MECHANICAL_GUARD_CODES and f.path in authored
        }
    )
    base = Path(root).resolve()
    fixes: list[dict[str, Any]] = []
    for rel in targets:
        target = (base / rel).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            continue
        if not target.is_file():
            continue
        text = target.read_text(encoding="utf-8", errors="replace")
        rewritten = _BRITISH_LICENSE_RE.sub(lambda m: _american_license(m.group(0)), text)
        if rewritten == text:
            continue
        for m in _BRITISH_LICENSE_RE.finditer(text):
            fixes.append(
                {
                    "path": rel,
                    "line": _line_of(text, m.start()),
                    "token": m.group(0),
                    "replacement": _american_license(m.group(0)),
                    "code": "british-spelling",
                }
            )
        target.write_text(rewritten, encoding="utf-8")
    return fixes


def validation_finding_evidence(
    root: Path,
    findings: tuple[ValidationFinding, ...] | list[ValidationFinding],
    limit: int = 20,
) -> list[dict[str, Any]]:
    """The exact offending lines for a retry brief, not a count of failures."""
    base = Path(root).resolve()
    evidence: list[dict[str, Any]] = []
    for finding in list(findings)[:limit]:
        text = ""
        if finding.line > 0 and finding.path:
            target = (base / finding.path).resolve()
            try:
                target.relative_to(base)
            except ValueError:
                target = None  # type: ignore[assignment]
            if target is not None and target.is_file():
                lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
                if 0 < finding.line <= len(lines):
                    text = lines[finding.line - 1].strip()[:400]
        evidence.append(
            {
                "path": finding.path,
                "line": finding.line,
                "code": finding.code,
                "message": finding.summary,
                "fix": finding.fix,
                "text": text,
            }
        )
    return evidence


def _raw_line(raw: dict[str, Any]) -> int:
    for key in ("line", "lineno"):
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
    return 0


def run_recipe_validate(
    sparkrun_bin: str,
    repo_dir: Path,
    recipe_rel_path: str,
    *,
    timeout_s: float = 60.0,
) -> tuple[
    list[ValidationFinding],
    list[ValidationFinding],
    list[ValidationFinding],
]:
    """Run the Pre-Production screen on one tracked recipe, no clone.

    ``sparkrun recipe validate --json`` plus the tracked-text guards, through
    the same parser and scanner that turn uses, so promotion and authoring
    cannot disagree about whether a recipe can pass validation.
    """
    try:
        proc = subprocess.run(
            [sparkrun_bin, "recipe", "validate", "--json", str(Path(repo_dir) / recipe_rel_path)],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return (
            [
                ValidationFinding(
                    severity="error",
                    code="validate-unavailable",
                    summary=f"sparkrun recipe validate could not run: {type(exc).__name__}: {exc}",
                    path=recipe_rel_path,
                )
            ],
            [],
            [],
        )
    errors, warnings, suggestions = parse_sparkrun_validate_json(
        proc.stdout,
        returncode=proc.returncode,
        recipe_rel_path=recipe_rel_path,
        stderr=proc.stderr,
    )
    # The Pre-Production turn also runs the tracked-text guards on the authored
    # file; screen them here too, or a card fails for a spelling it carried in.
    target = Path(repo_dir) / recipe_rel_path
    if target.is_file():
        errors.extend(
            scan_text_hygiene(recipe_rel_path, target.read_text(encoding="utf-8", errors="replace"))
        )
    return errors, warnings, suggestions


def parse_sparkrun_validate_json(
    raw_stdout: str,
    *,
    returncode: int,
    recipe_rel_path: str,
    stderr: str = "",
) -> tuple[list[ValidationFinding], list[ValidationFinding], list[ValidationFinding]]:
    """Parse ``sparkrun recipe validate --json`` structured issues strictly."""
    errors: list[ValidationFinding] = []
    warnings: list[ValidationFinding] = []
    suggestions: list[ValidationFinding] = []

    text = raw_stdout.strip()
    if not text:
        if returncode != 0:
            errors.append(
                ValidationFinding(
                    severity="error",
                    code="validate-empty-output",
                    summary=stderr.strip() or f"sparkrun recipe validate exited {returncode}",
                    path=recipe_rel_path,
                )
            )
        return errors, warnings, suggestions

    try:
        payload = json.loads(text)
    except ValueError as exc:
        errors.append(
            ValidationFinding(
                severity="error",
                code="validate-invalid-json",
                summary=f"invalid JSON from sparkrun recipe validate --json: {exc}",
                path=recipe_rel_path,
            )
        )
        return errors, warnings, suggestions

    issues = payload.get("issues", []) if isinstance(payload, dict) else []
    if not isinstance(issues, list):
        issues = []
    for raw in issues:
        if not isinstance(raw, dict):
            continue
        sev = str(raw.get("severity") or "error").strip().lower()
        finding = ValidationFinding(
            severity=sev,
            code=str(raw.get("code") or "validate-issue"),
            summary=str(raw.get("summary") or raw.get("message") or ""),
            fix=str(raw.get("fix") or ""),
            path=recipe_rel_path,
            line=_raw_line(raw),
        )
        if sev == "error":
            errors.append(finding)
        elif sev == "warning":
            warnings.append(finding)
        else:
            suggestions.append(finding)

    # Fail closed if sparkrun returned non-zero without structured error items.
    if returncode != 0 and not errors:
        errors.append(
            ValidationFinding(
                severity="error",
                code="validate-nonzero",
                summary=stderr.strip() or f"sparkrun recipe validate exited {returncode}",
                path=recipe_rel_path,
            )
        )
    return errors, warnings, suggestions


class IsolatedWorkspace:
    """Manages a disposable ``git clone --no-hardlinks`` checkout for one work item."""

    def __init__(
        self,
        *,
        source_repo: Path,
        workspaces_root: Path,
        item_id: str,
        run_id: str,
        path: Path | None = None,
        sparkrun_bin: str = "sparkrun",
        gh_bin: str = "gh",
        sparkrun_home: Path | None = None,
        push_remote: str = "origin",
        base_branch: str = "main",
        branch_name: str = "",
        resume_branch: bool = False,
    ) -> None:
        self.source_repo = source_repo.resolve()
        self.workspaces_root = workspaces_root.resolve()
        self.item_id = item_id
        self.run_id = run_id
        self.sparkrun_bin = sparkrun_bin
        self.gh_bin = gh_bin
        self.sparkrun_home = sparkrun_home
        self.push_remote = push_remote
        self.base_branch = base_branch
        self.branch_name = branch_name or f"autofactory/{item_id}"
        # A resume clone checks out the existing remote branch (a merge fix
        # repairs the PR in place) instead of starting a fresh feature branch.
        self.resume_branch = bool(resume_branch)
        # ``""`` until a base sync is attempted; ``synced`` when the branch
        # carries the remote base, ``skipped`` when the fetch failed and the
        # push falls back to today's source-head behaviour.
        self.base_sync = ""
        # A retried stage rebinds the retained clone so an uncommitted correction
        # is committed instead of being lost to a fresh ``item-run`` path.
        self.path = path.resolve() if path is not None else self.workspaces_root / f"{item_id}-{run_id}"

    def _run_git(self, args: list[str], *, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env.pop("GIT_INDEX_FILE", None)
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd or self.path),
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
            check=False,
        )
        if check and proc.returncode != 0:
            raise WorkspaceError(
                f"git {' '.join(args)} failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()[:300]}"
            )
        return proc

    def _base_ref(self) -> str:
        return f"refs/remotes/{self.push_remote}/{self.base_branch}"

    def tracked_at_base(self, rel_path: str) -> bool:
        """True when *rel_path* is a tracked file at the base ref (a deletion)."""
        clean = str(rel_path or "").strip()
        if not clean:
            return False
        return (
            self._run_git(
                ["cat-file", "-e", f"{self._base_ref()}:{clean}"], check=False
            ).returncode
            == 0
        )

    def _fetch_base(self) -> bool:
        """Fetch the base branch to its remote-tracking ref; False when it cannot."""
        try:
            self._run_git(
                [
                    "fetch",
                    self.push_remote,
                    f"+refs/heads/{self.base_branch}:{self._base_ref()}",
                ]
            )
        except WorkspaceError:
            return False
        return True

    def sync_base(self) -> bool:
        """Rebase HEAD onto the fetched base; False when the fetch failed.

        A no-op when the base is already an ancestor. A conflict aborts the
        rebase and raises ``base_sync_conflict: <paths>`` so the stage fails
        with a signature instead of opening a PR that is born conflicted.
        Public for stages that reuse a retained checkout: a pre-production
        workspace frozen at an older base must pick up fixes landed on main
        (shared profile/recipe changes) while keeping its own branch commits.
        """
        if not self._fetch_base():
            self.base_sync = "skipped"
            return False
        base_ref = self._base_ref()
        if (
            self._run_git(
                ["merge-base", "--is-ancestor", base_ref, "HEAD"], check=False
            ).returncode
            == 0
        ):
            self.base_sync = "synced"
            return True
        rebase = self._run_git(["rebase", base_ref], check=False)
        if rebase.returncode != 0:
            paths = [
                line.strip()
                for line in self._run_git(
                    ["diff", "--name-only", "--diff-filter=U"], check=False
                ).stdout.splitlines()
                if line.strip()
            ]
            self._run_git(["rebase", "--abort"], check=False)
            detail = ", ".join(paths) or (rebase.stderr or rebase.stdout).strip()[:200]
            raise WorkspaceError(f"base_sync_conflict: {detail or 'unknown'}")
        self.base_sync = "synced"
        return True

    def clone(self) -> Path:
        """Create a fresh disposable clone via ``git clone --no-hardlinks`` (never git worktree)."""
        self.workspaces_root.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            shutil.rmtree(self.path)
        self._run_git(
            ["clone", "--no-hardlinks", str(self.source_repo), str(self.path)],
            cwd=self.workspaces_root,
        )
        # A clone's origin is the local source path; point it at the source's
        # own origin so `gh pr create` sees a GitHub remote.
        upstream = self._run_git(
            ["config", "--get", "remote.origin.url"], cwd=self.source_repo, check=False
        ).stdout.strip()
        if upstream and upstream != str(self.source_repo):
            self._run_git(["remote", "set-url", "origin", upstream])
        if self.resume_branch:
            # Continue the branch that already backs the PR instead of resetting
            # a new one from the default branch.
            self._run_git(
                [
                    "fetch",
                    self.push_remote,
                    f"+refs/heads/{self.branch_name}:refs/remotes/{self.push_remote}/{self.branch_name}",
                ]
            )
            self._run_git(
                [
                    "checkout",
                    "-B",
                    self.branch_name,
                    f"refs/remotes/{self.push_remote}/{self.branch_name}",
                ]
            )
            return self.path
        # Create or reset the feature branch at the remote base tip, never the
        # source checkout's HEAD: a behind source clone would publish a
        # born-behind PR. The local clone already carries origin/<base>; the
        # fetch only refreshes it, and its failure keeps that ref as the start.
        self._fetch_base()
        base_ref = self._base_ref()
        has_base = (
            self._run_git(["rev-parse", "--verify", "--quiet", base_ref], check=False)
            .returncode
            == 0
        )
        self._run_git(
            ["checkout", "-B", self.branch_name, *([base_ref] if has_base else [])]
        )
        return self.path

    def cleanup(self) -> None:
        if self.path.exists():
            shutil.rmtree(self.path, ignore_errors=True)

    def _sparkrun_env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.sparkrun_home is not None:
            self.sparkrun_home.mkdir(parents=True, exist_ok=True)
            env["HOME"] = str(self.sparkrun_home)
        return env

    def validate_artifacts(
        self,
        *,
        recipe_rel_path: str,
        expected_model_repo: str = "",
        expected_model_revision: str = "",
        mod_rel_paths: tuple[str, ...] = (),
        extra_text_paths: tuple[str, ...] = (),
        render_nodes: int = 1,
        requires_remote_code: bool = False,
        tool_call_parser: str = "",
    ) -> WorkspaceValidationResult:
        """Run deterministic pre-PR validation: spec match, sparkrun validate --json, run -n, bash -n, py_compile, hygiene."""
        errors: list[ValidationFinding] = []
        warnings: list[ValidationFinding] = []
        suggestions: list[ValidationFinding] = []
        rendered_cmd = ""

        recipe_abs = (self.path / recipe_rel_path).resolve()
        try:
            recipe_abs.relative_to(self.path.resolve())
        except ValueError:
            errors.append(
                ValidationFinding(
                    severity="error",
                    code="path-escape",
                    summary=f"recipe_path escapes workspace: {recipe_rel_path!r}",
                    path=recipe_rel_path,
                )
            )
            return WorkspaceValidationResult(ok=False, recipe_path=recipe_rel_path, errors=tuple(errors))

        if not recipe_abs.is_file():
            errors.append(
                ValidationFinding(
                    severity="error",
                    code="missing-recipe",
                    summary=f"authored recipe file does not exist: {recipe_rel_path}",
                    path=recipe_rel_path,
                )
            )
            return WorkspaceValidationResult(ok=False, recipe_path=recipe_rel_path, errors=tuple(errors))

        # 1. Spec-to-recipe model & revision match.
        recipe_text = recipe_abs.read_text(encoding="utf-8")
        meta = parse_recipe_meta(recipe_text)
        if expected_model_repo and meta.model.partition(":")[0] != expected_model_repo.partition(":")[0]:
            errors.append(
                ValidationFinding(
                    severity="error",
                    code="model-mismatch",
                    summary=f"recipe model {meta.model!r} does not match expected {expected_model_repo!r}",
                    fix=f"set top-level model: {expected_model_repo} (keep any GGUF ':quant' suffix)",
                    path=recipe_rel_path,
                )
            )
        if expected_model_revision and meta.model_revision != expected_model_revision:
            errors.append(
                ValidationFinding(
                    severity="error",
                    code="revision-mismatch",
                    summary=(
                        f"recipe model_revision {meta.model_revision!r} does not match "
                        f"expected {expected_model_revision!r}"
                    ),
                    fix=f"set top-level model_revision: {expected_model_revision}",
                    path=recipe_rel_path,
                )
            )

        # 1b. A checkpoint that ships custom code needs --trust-remote-code on an engine serve command.
        if (
            requires_remote_code
            and re.search(r"\b(?:vllm|sglang)\s+serve\b", recipe_text)
            and "--trust-remote-code" not in recipe_text
        ):
            errors.append(
                ValidationFinding(
                    severity="error",
                    code="missing-trust-remote-code",
                    summary=(
                        "checkpoint ships custom code (auto_map in its hub configs) but the "
                        "engine serve command omits --trust-remote-code"
                    ),
                    fix="add --trust-remote-code to the vLLM/SGLang serve command",
                    path=recipe_rel_path,
                )
            )

        # 1c. A checkpoint whose chat template emits tool calls needs the vLLM
        # auto-tool-choice flags, and the parser name must match the template.
        if tool_call_parser and _VLLM_SERVE_RE.search(recipe_text):
            found = _TOOL_CALL_PARSER_RE.search(recipe_text)
            if (
                "--enable-auto-tool-choice" not in recipe_text
                or found is None
                or found.group(1).strip("'\"") != tool_call_parser
            ):
                errors.append(
                    ValidationFinding(
                        severity="error",
                        code="missing-tool-call-parser",
                        summary=(
                            "checkpoint's chat template emits tool calls but the vLLM serve "
                            f"command lacks --enable-auto-tool-choice --tool-call-parser {tool_call_parser}"
                        ),
                        fix=(
                            f"add --enable-auto-tool-choice --tool-call-parser {tool_call_parser} "
                            "to the vLLM serve command"
                        ),
                        path=recipe_rel_path,
                    )
                )

        # 2. Resolve each declared mod path: the recipe references a lane-local
        #    *directory* (`mods/<name>`), but a payload may also name one file.
        #    An absent path or an empty directory is the missing-mod guard.
        mod_files: list[tuple[str, Path]] = []
        for rel in mod_rel_paths:
            p = (self.path / rel).resolve()
            if p.is_dir():
                children = sorted(f for f in p.rglob("*") if f.is_file())
                if not children:
                    errors.append(
                        ValidationFinding(
                            severity="error",
                            code="missing-mod-file",
                            summary=f"declared mod directory has no files: {rel}",
                            path=rel,
                        )
                    )
                mod_files.extend(
                    (str(f.relative_to(self.path)), f) for f in children
                )
            elif p.is_file():
                mod_files.append((rel, p))
            else:
                errors.append(
                    ValidationFinding(
                        severity="error",
                        code="missing-mod-file",
                        summary=f"declared mod file missing: {rel}",
                        path=rel,
                    )
                )

        # 3. Hygiene scan on recipe + resolved mod files + extra edited files.
        errors.extend(scan_text_hygiene(recipe_rel_path, recipe_text))
        scan_targets = list(mod_files) + [
            (extra, (self.path / extra).resolve()) for extra in extra_text_paths
        ]
        for rel, p in scan_targets:
            if p.is_file():
                errors.extend(scan_text_hygiene(rel, p.read_text(encoding="utf-8", errors="replace")))

        # 4. Syntax checks on mods (.sh via bash -n, .py via py_compile).
        for rel, p in mod_files:
            if p.suffix == ".sh":
                proc = subprocess.run(["bash", "-n", str(p)], capture_output=True, text=True, timeout=30, check=False)
                if proc.returncode != 0:
                    errors.append(
                        ValidationFinding(
                            severity="error",
                            code="bash-syntax-error",
                            summary=proc.stderr.strip() or f"bash -n failed on {rel}",
                            path=rel,
                        )
                    )
            elif p.suffix == ".py":
                try:
                    py_compile.compile(str(p), doraise=True)
                except py_compile.PyCompileError as exc:
                    errors.append(
                        ValidationFinding(
                            severity="error",
                            code="python-syntax-error",
                            summary=str(exc),
                            path=rel,
                        )
                    )

        # 5. sparkrun recipe validate --json
        env = self._sparkrun_env()
        val_proc = subprocess.run(
            [self.sparkrun_bin, "recipe", "validate", "--json", str(recipe_abs)],
            cwd=str(self.path),
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
            check=False,
        )
        v_err, v_warn, v_sugg = parse_sparkrun_validate_json(
            val_proc.stdout,
            returncode=val_proc.returncode,
            recipe_rel_path=recipe_rel_path,
            stderr=val_proc.stderr,
        )
        errors.extend(v_err)
        warnings.extend(v_warn)
        suggestions.extend(v_sugg)

        # 6. sparkrun run -n dry-run render check (only if validate had no errors).
        # Render the item's real node count on RFC 5737 test hosts; a single
        # placeholder host makes every TP>=2 recipe fail its capacity check.
        if not v_err:
            render_host = ",".join(
                f"198.51.100.{31 + i}" for i in range(max(1, int(render_nodes)))
            )
            ren_proc = subprocess.run(
                [self.sparkrun_bin, "run", str(recipe_abs), "-H", render_host, "-n"],
                cwd=str(self.path),
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
                check=False,
            )
            rendered_cmd = ren_proc.stdout.strip()
            if ren_proc.returncode != 0:
                # The dry run exits 0 whenever it renders, warnings included, so the
                # exit code alone decides failure; strip the advisory Hub warning
                # because it precedes the real Error line and otherwise becomes the
                # finding's whole summary (item-5fccc968600a).
                diagnostic = "\n".join(
                    line
                    for line in ren_proc.stderr.splitlines()
                    if _HF_UNAUTH_WARNING not in line
                ).strip()
                failure = diagnostic or f"sparkrun run -n exited {ren_proc.returncode}"
                errors.append(
                    ValidationFinding(
                        severity="error",
                        code="render-failed",
                        summary=failure[:300],
                        path=recipe_rel_path,
                    )
                )

        return WorkspaceValidationResult(
            ok=(len(errors) == 0),
            recipe_path=recipe_rel_path,
            errors=tuple(errors),
            warnings=tuple(warnings),
            suggestions=tuple(suggestions),
            rendered_command=rendered_cmd,
        )

    def _stage_paths(self, paths: list[str] | tuple[str, ...]) -> None:
        """Stage explicit pathspecs, including deletions of tracked files.

        A declared deletion has no worktree path left for ``git add`` to match,
        so it is staged with ``git rm --cached --ignore-unmatch`` instead.
        """
        existing = [
            path
            for path in paths
            if (self.path / path).exists() or (self.path / path).is_symlink()
        ]
        missing = [path for path in paths if path not in existing]
        if existing:
            self._run_git(["add", "-A", "--", *existing])
        if missing:
            self._run_git(
                ["rm", "-r", "--cached", "--ignore-unmatch", "--", *missing]
            )

    def changed_paths(self, paths: list[str] | tuple[str, ...]) -> list[str]:
        """Stage the pathspecs and return the files that differ from the branch base."""
        if not paths:
            return []
        self._stage_paths(paths)
        base = f"origin/{self.base_branch}"
        diff = self._run_git(["diff", "--name-only", "--no-renames", base], check=False)
        if diff.returncode != 0:
            diff = self._run_git(["diff", "--cached", "--name-only", "--no-renames"])
        return [line.strip() for line in diff.stdout.splitlines() if line.strip()]

    def commit_and_push(
        self,
        *,
        paths: list[str] | tuple[str, ...],
        message: str,
        push: bool = True,
    ) -> str:
        """Stage explicit pathspecs, commit inside isolated clone, and optionally push branch."""
        if not paths:
            raise WorkspaceError("paths must be non-empty for commit_and_push")
        self._stage_paths(paths)
        diff = self._run_git(["diff", "--cached", "--name-only"])
        if not diff.stdout.strip():
            dirty = self._run_git(
                ["status", "--porcelain", "--untracked-files=no"], check=False
            )
            if not dirty.stdout.strip():
                # The validated artifact is byte-identical to main (for example,
                # a recipe an earlier run already landed): nothing to commit is
                # success, and HEAD is the commit to build on. A clean tree may
                # still carry commits the agent made itself (a merge-fix
                # resolution), and sync_base may have rebased them onto a moved
                # base; publish that head, but never an empty branch.
                self.sync_base()
                sha = self._run_git(["rev-parse", "HEAD"]).stdout.strip()
                base = self._run_git(
                    ["rev-parse", "--verify", "--quiet", self._base_ref()], check=False
                )
                if push and base.returncode == 0 and base.stdout.strip() != sha:
                    self._push_branch_with_lease()
                return sha
            raise WorkspaceError("no staged changes to commit")
        # The clone carries the repo's own hook; a message it would refuse is refused here
        # too, so a factory commit cannot land a subject a human's hook rejects.
        rejected = validate_message(message, self.path / ".githooks" / "commit-msg")
        if rejected:
            raise WorkspaceError(rejected)
        # Ensure author identity exists in isolated clone (CI / temp test repos).
        self._run_git(
            [
                "-c",
                "user.name=autofactory",
                "-c",
                "user.email=autofactory@local",
                "commit",
                "-m",
                message,
            ]
        )
        # Rebase onto the live base before publishing: a no-op when the base is
        # an ancestor, a refusal (``base_sync_conflict``) when the base touched
        # the same lines, and a fallback push when the fetch itself failed.
        self.sync_base()
        sha = self._run_git(["rev-parse", "HEAD"]).stdout.strip()
        if push:
            self._push_branch_with_lease()
        return sha

    def _remote_branch_sha(self) -> str:
        """Authoritative remote tip for our branch via ``git ls-remote`` ('' when absent)."""
        proc = self._run_git(
            ["ls-remote", "--heads", self.push_remote, f"refs/heads/{self.branch_name}"],
            check=False,
        )
        if proc.returncode != 0:
            return ""
        for line in proc.stdout.splitlines():
            branch_sha, _, ref = line.partition("\t")
            if ref.strip() == f"refs/heads/{self.branch_name}":
                return branch_sha.strip()
        return ""

    def _push_branch_with_lease(self) -> None:
        """Push our branch leasing against its current remote tip; retry once on a stale rejection."""
        for attempt in (1, 2):
            remote_sha = self._remote_branch_sha()
            lease = (
                f"refs/heads/{self.branch_name}:{remote_sha}"
                if remote_sha
                else f"refs/heads/{self.branch_name}:"
            )
            try:
                self._run_git(
                    [
                        "push",
                        "-u",
                        self.push_remote,
                        f"HEAD:refs/heads/{self.branch_name}",
                        f"--force-with-lease={lease}",
                    ]
                )
                return
            except WorkspaceError:
                if attempt == 2:
                    raise

    def open_or_update_pr(
        self,
        *,
        title: str,
        body: str,
        commit_sha: str,
    ) -> PublishedPR:
        """Create or update a GitHub PR for ``autofactory/<item-id>`` via ``gh``."""
        view = subprocess.run(
            [
                self.gh_bin,
                "pr",
                "view",
                self.branch_name,
                "--json",
                "url,title,state,mergedAt,closedAt",
            ],
            cwd=str(self.path),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if view.returncode == 0 and view.stdout.strip():
            try:
                viewed = json.loads(view.stdout)
                url = str(viewed.get("url") or "")
            except (ValueError, AttributeError):
                viewed = {}
                url = view.stdout.strip()
            subprocess.run(
                [self.gh_bin, "pr", "edit", self.branch_name, "--title", title, "--body", body],
                cwd=str(self.path),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            return PublishedPR(
                branch=self.branch_name,
                commit_sha=commit_sha,
                pr_url=url,
                created=False,
                title=str(viewed.get("title") or title),
                state=str(viewed.get("state") or ""),
                merged_at=str(viewed.get("mergedAt") or ""),
                closed_at=str(viewed.get("closedAt") or ""),
            )

        create = subprocess.run(
            [
                self.gh_bin,
                "pr",
                "create",
                "--base",
                self.base_branch,
                "--head",
                self.branch_name,
                "--title",
                title,
                "--body",
                body,
            ],
            cwd=str(self.path),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if create.returncode != 0:
            raise WorkspaceError(
                f"gh pr create failed (rc={create.returncode}): {(create.stderr or create.stdout).strip()[:300]}"
            )
        url = create.stdout.strip().splitlines()[-1].strip() if create.stdout.strip() else ""
        return PublishedPR(
            branch=self.branch_name,
            commit_sha=commit_sha,
            pr_url=url,
            created=True,
            title=title,
            state="OPEN",
        )

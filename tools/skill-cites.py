#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep skills honest about the code they cite.

Why this exists.  A skill is prose with `path:line` claims inside it; the line
moves, the prose does not, and the next agent reads a pointer to the wrong
function.  This tool resolves every citation against one repo root, checks that
the anchor the skill names beside it is really there, and checks the parts a
parser can prove: YAML frontmatter, the CLI verbs the skill names, and its own
`skill://` name.

The anchor rule.  An anchor is a short code span (or quoted literal) named next
to the cite.  A cite is `ok` when that anchor is on the cited line or inside the
cited range.  A unique anchor found elsewhere in the file is a *shift*: drift,
even when it is only 1-3 lines away, because a two-line shift is still a line
number no reader can trust.  When no exact anchor exists, a token match within
+/-3 lines is accepted -- that is the tolerance for a phrase the file spells
across lines.  A wrong anchor at the right line is drift.  The anchor must be a
literal token from the cited line, not a schematic like `spec`; a schematic is
drift.

`--fix` repairs only a shifted line number whose anchor is found exactly once
within +/-40 lines, and prints every rewrite.  It refuses an ambiguous anchor.

Usage:
    tools/skill-cites.py --repo .                       # repo-scope skills
    tools/skill-cites.py --repo . --include-managed     # + ~/.omp managed skills
    tools/skill-cites.py --repo . path/to/skill-dir ... # explicit dirs or SKILL.md
    tools/skill-cites.py --repo . --json
    tools/skill-cites.py --repo . --fix

Exit: 0 clean (SKIPPED halves are clean), 1 drift/failure, 2 cannot run.
Stdlib only, no network, no git requirement.
"""

from __future__ import annotations

import argparse
import bisect
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

SKILL_FILE = "SKILL.md"
REPO_SKILLS = Path(".omp") / "skills"
MANAGED_SKILLS = Path.home() / ".omp" / "agent" / "managed-skills"

EXTENSIONS = (
    "py|md|sh|ya?ml|toml|json|jsonl|js|ts|tsx|jsx|css|html|jinja|cfg|ini|txt"
)
CITE_RE = re.compile(
    rf"(?P<path>(?:~?[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:{EXTENSIONS})):"
    r"(?P<lines>\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*)"
)
CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
# The legacy autofactory CLI retires with its package; Temporal's CLI is a repo-local
# deploy script, not an installed PATH binary, so only sparkrun's verbs are checked.
CLI_RE = re.compile(r"\b(sparkrun)\s+([a-z][a-z0-9-]*)")
SKILL_URI_RE = re.compile(r"skill://([A-Za-z0-9][A-Za-z0-9._-]*)")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

NEAR_LINES = 3
FIX_WINDOW = 40
HELP_TIMEOUT = 15

GENERIC_ANCHORS = {
    "help", "--help", "-h", "true", "false", "none", "null", "ok", "drift",
    "missing", "skipped", "readme", "skill.md", "path:line", "todo", "wip",
}
STOP_WORDS = {
    "the", "and", "for", "with", "from", "into", "that", "this", "when",
    "then", "than", "are", "was", "has", "have", "not", "but", "its",
}


@dataclass
class Range:
    start: int
    end: int

    def as_text(self) -> str:
        return str(self.start) if self.start == self.end else f"{self.start}-{self.end}"


@dataclass
class Cite:
    skill: str
    skill_path: Path
    raw: str
    path: str
    ranges: list[Range]
    source_line: int
    anchor: str = ""
    adjacent: bool = False
    root: str = ""
    searched_roots: list[str] = field(default_factory=list)
    status: str = "unchecked"
    detail: str = ""
    text: str = ""
    fix: str = ""

    @property
    def ranges_text(self) -> str:
        return ",".join(r.as_text() for r in self.ranges)


@dataclass
class SkillResult:
    name: str
    path: Path
    frontmatter: str = "ok"
    frontmatter_detail: str = ""
    cites: list[Cite] = field(default_factory=list)
    cli: list[dict] = field(default_factory=list)
    selfrefs: list[dict] = field(default_factory=list)
    skipped_cli: list[str] = field(default_factory=list)


@dataclass
class Fix:
    skill: str
    skill_path: Path
    old: str
    new: str
    anchor: str
    line: int
    source_line: int


def die(message: str) -> None:
    print(f"skill-cites: {message}", file=sys.stderr)
    raise SystemExit(2)


def unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        inner = value[1:-1]
        if value[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner
    return value


def parse_frontmatter(text: str) -> tuple[dict[str, str] | None, str]:
    """A minimal YAML subset: top-level `key: value`, quotes, and |/> blocks.

    This deliberately is not PyYAML: skills live under `$HOME` on machines with
    no repo venv, and the fields this tool needs are two top-level scalars.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, "missing opening --- fence"
    end = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            end = index
            break
    if end is None:
        return None, "missing closing --- fence"
    block = lines[1:end]
    data: dict[str, str] = {}
    index = 0
    while index < len(block):
        raw = block[index]
        if not raw.strip() or raw.lstrip().startswith("#"):
            index += 1
            continue
        if raw[:1].isspace():
            return None, f"frontmatter line {index + 2}: unexpected indentation"
        match = re.match(r"^([A-Za-z0-9_-]+):(?:[ \t]*(.*))?$", raw)
        if not match:
            return None, f"frontmatter line {index + 2}: not a key: value pair"
        key, value = match.group(1), (match.group(2) or "").strip()
        if key in data:
            return None, f"frontmatter line {index + 2}: duplicate key {key!r}"
        if re.fullmatch(r"[|>][+-]?", value):
            block_lines: list[str] = []
            fold = value.startswith(">")
            index += 1
            while index < len(block) and (block[index][:1].isspace() or not block[index].strip()):
                block_lines.append(block[index].strip())
                index += 1
            value = (" " if fold else "\n").join(x for x in block_lines if x)
        else:
            value = unquote(value)
            index += 1
            if not value:
                # A nested mapping or list (x-omp-provenance, sessions) is not ours.
                while index < len(block) and (block[index][:1].isspace() or not block[index].strip()):
                    index += 1
        data[key] = value
    return data, ""


def find_cite(raw_path: str, roots: list[Path]) -> tuple[Path | None, Path | None, list[Path]]:
    """The first root that contains the path; an absolute path bypasses the roots."""
    candidate = Path(raw_path).expanduser()
    if candidate.is_absolute():
        return (candidate if candidate.is_file() else None), None, [candidate]
    for root in roots:
        path = root / raw_path
        if path.is_file():
            return path, root, roots
    return None, None, roots


def line_offsets(text: str) -> tuple[list[int], list[str]]:
    lines = text.splitlines(keepends=True)
    offsets: list[int] = []
    position = 0
    for line in lines:
        offsets.append(position)
        position += len(line)
    return offsets, lines


def line_index(offsets: list[int], position: int) -> int:
    return max(0, bisect.bisect_right(offsets, position) - 1)


def norm(value: str) -> str:
    value = value.lower().replace("`", " ")
    value = re.sub(r"[^a-z0-9_./-]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def anchor_ok(anchor: str, window: str) -> bool:
    a, w = norm(anchor), norm(window)
    if not a:
        return False
    if a in w:
        return True
    tokens = [t for t in a.split() if len(t) >= 3 and t not in STOP_WORDS]
    if not tokens:
        token = a.strip("-./_")
        return bool(token) and token in w
    return all(token in w for token in tokens)


def valid_anchor(span: str) -> bool:
    span = span.strip()
    if not span or len(span) > 80 or len(span.split()) > 6:
        return False
    if span.lower() in GENERIC_ANCHORS:
        return False
    if CITE_RE.search(span) or SKILL_URI_RE.search(span):
        return False
    if span.startswith("sparkrun "):
        return False
    if any(ch in span for ch in "$=<>"):
        return False
    if ("(" in span or ")" in span) and not span.startswith(("def ", "class ")):
        return False
    return True


def extract_anchor(text: str, match: re.Match[str]) -> tuple[str, bool]:
    """The anchor is the code span adjacent to the cite, not any span on the line.

    A span elsewhere on the line can belong to another clause; using it would make
    an unrelated token decide this cite.  Adjacent spans are a claim, so they are
    checked strictly; a non-adjacent span is only a hint (see `evaluate_cite`).
    """
    offsets, lines = line_offsets(text)
    index = line_index(offsets, match.start())
    line = lines[index]
    before = line[: match.start() - offsets[index]].rstrip()
    after = line[match.end() - offsets[index]:].lstrip()
    if before.endswith("`"):
        before = before[:-1]
    if after.startswith("`"):
        after = after[1:]
    near = re.search(r"`([^`\n]+)`\s*\(?\s*$", before)
    if near and valid_anchor(near.group(1)):
        return near.group(1).strip(), True
    near = re.match(r"\s*\)?\s*`([^`\n]+)`", after)
    if near and valid_anchor(near.group(1)):
        return near.group(1).strip(), True
    spans = [span.group(1).strip() for span in CODE_SPAN_RE.finditer(line)
             if valid_anchor(span.group(1))]
    return (spans[0] if spans else ""), False


def read_lines(path: Path) -> list[str] | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None


def evaluate_cite(cite: Cite, file_lines: list[str] | None) -> None:
    if file_lines is None:
        cite.status = "missing"
        cite.detail = ("file not found under: " + ", ".join(cite.searched_roots)
                       if cite.searched_roots else "file not found")
        return
    for rng in cite.ranges:
        if rng.start < 1 or rng.end < rng.start or rng.end > len(file_lines):
            cite.status, cite.detail = "missing", f"line(s) outside 1..{len(file_lines)}"
            return
    first = cite.ranges[0]
    cited_lines = set()
    for rng in cite.ranges:
        cited_lines.update(range(rng.start, rng.end + 1))
    cite.text = file_lines[first.start - 1].strip()
    if not cite.anchor:
        cite.status = "unchecked"
        cite.detail = "no anchor named beside the cite"
        return

    needle = norm(cite.anchor)
    exact_hits = [] if not needle else [
        number for number, line in enumerate(file_lines, start=1) if needle in norm(line)
    ]
    if any(number in cited_lines for number in exact_hits):
        cite.status = "ok"
        cite.detail = "anchor on the cited line"
        return
    unique = sorted(set(exact_hits))
    if cite.adjacent and len(unique) == 1:
        cite.status = "drift"
        cite.detail = f"anchor is at line {unique[0]}, not {cite.ranges_text}"
        return

    low = first.start - NEAR_LINES
    high = cite.ranges[-1].end + NEAR_LINES
    window = "\n".join(file_lines[max(0, low - 1): high])
    if anchor_ok(cite.anchor, window):
        cite.status = "ok"
        cite.detail = f"anchor within +/-{NEAR_LINES} lines"
    elif cite.adjacent:
        cite.status = "drift"
        cite.detail = "anchor not at the cited line or within tolerance"
    else:
        cite.status = "unchecked"
        cite.detail = "no adjacent anchor; nearby spans do not match"


def scan_skill(path: Path, repo: Path, extra_roots: list[Path] | None = None) -> SkillResult:
    roots = [repo, *(extra_roots or [])]
    result = SkillResult(name=path.parent.name, path=path)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        result.frontmatter = "error"
        result.frontmatter_detail = str(exc)
        return result

    front, error = parse_frontmatter(text)
    if error:
        result.frontmatter = "error"
        result.frontmatter_detail = error
    else:
        assert front is not None
        name = front.get("name", "").strip()
        description = front.get("description", "").strip()
        if not name:
            result.frontmatter = "error"
            result.frontmatter_detail = "frontmatter has no name"
        elif not NAME_RE.match(name):
            result.frontmatter = "error"
            result.frontmatter_detail = f"name {name!r} is not lowercase/identifier-shaped"
        elif not description:
            result.frontmatter = "error"
            result.frontmatter_detail = "frontmatter has no description"
        else:
            result.name = name

    # CLI verbs: only the ones a skill writes in backticks, first token after the binary.
    seen_cli: set[tuple[str, str]] = set()
    for span in CODE_SPAN_RE.finditer(text):
        inside = span.group(1)
        for match in CLI_RE.finditer(inside):
            if match.start() and inside[match.start() - 1] not in " \t(":
                continue  # `<sparkrun python>` / `.../sparkrun` is a placeholder or a path
            binary, verb = match.group(1), match.group(2)
            if (binary, verb) in seen_cli:
                continue
            seen_cli.add((binary, verb))
            result.cli.append({"binary": binary, "verb": verb, "status": "", "detail": ""})

    # skill:// self-references must name this skill.
    for match in SKILL_URI_RE.finditer(text):
        referenced = match.group(1)
        result.selfrefs.append({
            "referenced": referenced,
            "status": "ok" if referenced == result.name else "drift",
            "detail": "" if referenced == result.name else f"frontmatter name is {result.name!r}",
        })

    cache: dict[Path, list[str] | None] = {}
    offsets, _lines = line_offsets(text)
    for match in CITE_RE.finditer(text):
        raw_path = match.group("path")
        if "://" in raw_path or "://" in text[max(0, match.start() - 8): match.start()]:
            continue
        if any(ch in raw_path for ch in "*?["):
            continue
        resolved, root, searched = find_cite(raw_path, roots)
        lines = None
        if resolved is not None:
            if resolved not in cache:
                cache[resolved] = read_lines(resolved)
            lines = cache[resolved]
        ranges = []
        for part in match.group("lines").split(","):
            start_text, _, end_text = part.partition("-")
            ranges.append(Range(int(start_text), int(end_text or start_text)))
        cite = Cite(
            skill=result.name,
            skill_path=path,
            raw=match.group(0),
            path=raw_path,
            ranges=ranges,
            source_line=line_index(offsets, match.start()) + 1,
            root=str(root) if root is not None else "",
            searched_roots=[str(item) for item in searched],
        )
        cite.anchor, cite.adjacent = extract_anchor(text, match)
        evaluate_cite(cite, lines)
        result.cites.append(cite)

    return result


def find_anchor_line(cite: Cite, file_lines: list[str]) -> tuple[int | None, list[int]]:
    needle = norm(cite.anchor)
    if not needle:
        return None, []
    hits = [number for number, line in enumerate(file_lines, start=1) if needle in norm(line)]
    return (hits[0] if len(hits) == 1 else None), hits


def plan_fixes(results: list[SkillResult], repo: Path, extra_roots: list[Path]) -> list[Fix]:
    roots = [repo, *extra_roots]
    fixes: list[Fix] = []
    for result in results:
        for cite in result.cites:
            if cite.status != "drift" or not cite.anchor or len(cite.ranges) != 1:
                continue
            path, _root, _searched = find_cite(cite.path, roots)
            file_lines = read_lines(path) if path is not None else None
            if file_lines is None:
                continue
            line, hits = find_anchor_line(cite, file_lines)
            if line is None:
                continue
            rng = cite.ranges[0]
            shift = line - rng.start
            if shift == 0 or abs(shift) > FIX_WINDOW:
                continue
            new_start, new_end = line, line + (rng.end - rng.start)
            if new_end > len(file_lines):
                continue
            fixes.append(Fix(
                skill=result.name,
                skill_path=result.path,
                old=cite.raw,
                new=cite.raw[: cite.raw.rfind(":") + 1] + Range(new_start, new_end).as_text(),
                anchor=cite.anchor,
                line=new_start,
                source_line=cite.source_line,
            ))
    return fixes


def apply_fixes(fixes: list[Fix], stream=sys.stdout) -> int:
    """Rewrite the line specs, right-to-left per file so offsets stay valid."""
    changed = 0
    by_file: dict[Path, list[Fix]] = {}
    for fix in fixes:
        by_file.setdefault(fix.skill_path, []).append(fix)
    for path, items in by_file.items():
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for fix in sorted(items, key=lambda item: item.source_line, reverse=True):
            index = fix.source_line - 1
            if index < 0 or index >= len(lines) or fix.old not in lines[index]:
                continue
            lines[index] = lines[index].replace(fix.old, fix.new, 1)
            print(f"FIX {path.parent.name}: {fix.old} -> {fix.new} "
                  f"(anchor {fix.anchor!r} at line {fix.line})", file=stream)
            changed += 1
        path.write_text("".join(lines), encoding="utf-8")
    return changed


class HelpCache:
    def __init__(self) -> None:
        self._cache: dict[tuple[str, ...], subprocess.CompletedProcess[str] | None] = {}

    def help(self, binary: str, prefix: tuple[str, ...]) -> subprocess.CompletedProcess[str] | None:
        key = (binary, *prefix)
        if key in self._cache:
            return self._cache[key]
        argv = [binary, *prefix, "--help"]
        try:
            out = subprocess.run(argv, capture_output=True, text=True, timeout=HELP_TIMEOUT)
            if out.returncode != 0:
                out = subprocess.run([binary, *prefix, "-h"], capture_output=True,
                                     text=True, timeout=HELP_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            out = None
        self._cache[key] = out
        return out


def check_cli(result: SkillResult, helps: HelpCache) -> None:
    available: dict[str, bool] = {}
    for item in result.cli:
        binary = item["binary"]
        if binary not in available:
            available[binary] = shutil.which(binary) is not None
        if not available[binary]:
            item["status"] = "skipped"
            item["detail"] = f"{binary} not on PATH"
            result.skipped_cli.append(binary)
            continue
        out = helps.help(binary, ())
        if out is None or out.returncode != 0:
            item["status"] = "drift"
            item["detail"] = f"{binary} --help could not run"
            continue
        words = set(re.findall(r"[a-z][a-z0-9-]*", out.stdout.lower()))
        if item["verb"] in words:
            item["status"] = "ok"
            item["detail"] = "verb in --help"
        else:
            item["status"] = "drift"
            item["detail"] = f"verb {item['verb']!r} not in `{binary} --help`"


def discover(paths: list[str], repo: Path, include_managed: bool) -> list[Path]:
    found: list[Path] = []
    if paths:
        for raw in paths:
            path = Path(raw).expanduser()
            if path.is_file() and path.name == SKILL_FILE:
                found.append(path)
            elif path.is_dir() and (path / SKILL_FILE).is_file():
                found.append(path / SKILL_FILE)
            elif path.is_dir():
                found.extend(sorted(path.glob(f"*/{SKILL_FILE}")))
            else:
                die(f"no such skill directory or SKILL.md: {raw}")
    else:
        found.extend(sorted((repo / REPO_SKILLS).glob(f"*/{SKILL_FILE}")))
    if include_managed:
        found.extend(sorted(MANAGED_SKILLS.glob(f"*/{SKILL_FILE}")))
    unique: dict[Path, Path] = {}
    for path in found:
        unique.setdefault(path.resolve(), path)
    return list(unique.values())


def counts_cites(result: SkillResult) -> dict[str, int]:
    counts = {"ok": 0, "drift": 0, "missing": 0, "unchecked": 0}
    for cite in result.cites:
        counts[cite.status] = counts.get(cite.status, 0) + 1
    return counts


def skill_ok(result: SkillResult) -> bool:
    if result.frontmatter != "ok":
        return False
    if any(cite.status in {"drift", "missing"} for cite in result.cites):
        return False
    if any(item["status"] == "drift" for item in result.cli):
        return False
    if any(ref["status"] != "ok" for ref in result.selfrefs):
        return False
    return True


def print_table(results: list[SkillResult], fixes: list[Fix]) -> None:
    rows: list[tuple[str, str, str, str, str]] = []
    for result in results:
        if result.frontmatter != "ok":
            rows.append((result.name, "(frontmatter)", "-", "drift",
                         result.frontmatter_detail))
        for cite in result.cites:
            rows.append((result.name, cite.raw, cite.ranges_text, cite.status,
                         cite.text or cite.detail))
        for item in result.cli:
            rows.append((result.name, f"`{item['binary']} {item['verb']}`", "-",
                         item["status"], item["detail"]))
        for ref in result.selfrefs:
            rows.append((result.name, f"skill://{ref['referenced']}", "-",
                         ref["status"], ref["detail"] or "matches frontmatter"))
    widths = [4, 4, 4, 6, 8]
    for row in rows:
        for index in range(3):
            widths[index] = max(widths[index], len(row[index]))
    print(f"{'skill':<{widths[0]}}  {'cite':<{widths[1]}}  {'line':<{widths[2]}}  "
          f"{'status':<{widths[3]}}  resolved")
    print("-" * (sum(widths) + 12))
    for skill, cite, lines, status, text in rows:
        shown = textwrap.shorten(text, width=72, placeholder="...")
        print(f"{skill:<{widths[0]}}  {cite:<{widths[1]}}  {lines:<{widths[2]}}  "
              f"{status:<{widths[3]}}  {shown}")
    if fixes:
        print("\nfixes:")
        for fix in fixes:
            print(f"  {fix.skill}: {fix.old} -> {fix.new} "
                  f"(anchor {fix.anchor!r} at line {fix.line})")


def machine(results: list[SkillResult], fixes: list[Fix], repo: Path,
            roots: list[Path]) -> dict:
    by_root = {str(root): 0 for root in roots}
    for result in results:
        for cite in result.cites:
            if cite.root:
                by_root[cite.root] = by_root.get(cite.root, 0) + 1
    return {
        "repo": str(repo),
        "roots": [str(root) for root in roots],
        "by_root": by_root,
        "ok": all(skill_ok(result) for result in results),
        "skills": [
            {
                "name": result.name,
                "path": str(result.path),
                "frontmatter": result.frontmatter,
                "frontmatter_detail": result.frontmatter_detail,
                "counts": counts_cites(result),
                "cites": [
                    {
                        "cite": cite.raw,
                        "path": cite.path,
                        "ranges": cite.ranges_text,
                        "source_line": cite.source_line,
                        "anchor": cite.anchor,
                        "status": cite.status,
                        "detail": cite.detail,
                        "resolved": cite.text,
                        "root": cite.root,
                        "searched_roots": cite.searched_roots,
                    }
                    for cite in result.cites
                ],
                "cli": result.cli,
                "selfrefs": result.selfrefs,
                "ok": skill_ok(result),
            }
            for result in results
        ],
        "fixes": [
            {"skill": fix.skill, "old": fix.old, "new": fix.new,
             "anchor": fix.anchor, "line": fix.line}
            for fix in fixes
        ],
        "skipped_cli": sorted({binary for result in results for binary in result.skipped_cli}),
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="skill-cites.py",
        description="Check skill citations, frontmatter, CLI verbs and skill:// names.",
        epilog="An anchor must be a literal token from the cited line (or an adjacent "
               "code span), not a schematic like `spec`; a schematic anchor is drift.",
    )
    parser.add_argument("paths", nargs="*", help="skill directories or SKILL.md files")
    parser.add_argument("--repo", default=".", help="root the cited paths resolve against")
    parser.add_argument("--extra-root", action="append", default=[], metavar="PATH",
                        help="additional root to resolve a cite under, in order (repeatable)")
    parser.add_argument("--include-managed", action="store_true",
                        help="also scan ~/.omp/agent/managed-skills/*/SKILL.md")
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--fix", action="store_true",
                        help="rewrite a shifted line number when its anchor is unique")
    args = parser.parse_args(argv)

    repo = Path(args.repo).expanduser().resolve()
    if not repo.is_dir():
        die(f"--repo is not a directory: {args.repo}")
    extra_roots: list[Path] = []
    for raw_root in args.extra_root:
        root = Path(raw_root).expanduser().resolve()
        if not root.is_dir():
            die(f"--extra-root is not a directory: {raw_root}")
        extra_roots.append(root)
    roots = [repo, *extra_roots]

    skills = discover(args.paths, repo, args.include_managed)
    if not skills:
        print("skill-cites: SKIPPED no skill directories found")
        if args.as_json:
            print(json.dumps({"repo": str(repo), "ok": True, "skills": [], "fixes": [],
                              "skipped": "no skills"}, indent=2, sort_keys=True))
        return 0

    helps = HelpCache()
    fixes: list[Fix] = []
    if args.fix:
        first_pass = [scan_skill(path, repo, extra_roots) for path in skills]
        for result in first_pass:
            check_cli(result, helps)
        fixes = plan_fixes(first_pass, repo, extra_roots)
        if fixes:
            apply_fixes(fixes, sys.stderr if args.as_json else sys.stdout)

    results = [scan_skill(path, repo, extra_roots) for path in skills]
    for result in results:
        check_cli(result, helps)

    bad = not all(skill_ok(result) for result in results)
    if args.as_json:
        print(json.dumps(machine(results, fixes, repo, roots), indent=2, sort_keys=True))
    else:
        print_table(results, fixes)
        total = {key: 0 for key in ("ok", "drift", "missing", "unchecked")}
        for result in results:
            for key, value in counts_cites(result).items():
                total[key] += value
        print(f"\nskills {len(results)}  cites {sum(total.values())}  "
              f"ok {total['ok']}  drift {total['drift']}  missing {total['missing']}  "
              f"unchecked {total['unchecked']}")
        by_root: dict[str, int] = {}
        for result in results:
            for cite in result.cites:
                if cite.root:
                    by_root[cite.root] = by_root.get(cite.root, 0) + 1
        print("roots:")
        for root in roots:
            print(f"  {root}: {by_root.get(str(root), 0)} resolved")
        if any(result.frontmatter != "ok" for result in results):
            print("frontmatter: drift")
        if any(item["status"] == "drift" for result in results for item in result.cli):
            print("cli verbs: drift")
        skipped = sorted({binary for result in results for binary in result.skipped_cli})
        if skipped:
            print(f"cli: SKIPPED ({', '.join(skipped)} not on PATH)")
        if fixes:
            print(f"fixes applied: {len(fixes)}")
        print("result:", "DRIFT" if bad else "clean")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Reject a PR body that does not follow `.github/pull_request_template.md`.

Why this exists.  A template nobody checks is a suggestion: the PR is where the next reader
learns what changed and what was actually verified, and an empty "Verification" section is
indistinguishable from a description that was never read.  So the shape is checked in CI on
`pull_request` and the factory composes its bodies in the same shape
(`autofactory/autofactory/commit_message.py`).

Skipped by the workflow, not here: Dependabot and Renovate write their own bodies, and
`merge_group` carries no body at all.

Usage:
    python3 tools/check-pr-body.py --body-file pr.md
    printf '%s' "$PR_BODY" | python3 tools/check-pr-body.py

Exit: 0 the body follows the template, 1 it does not (reasons on stderr), 2 the tool could not run.
"""

from __future__ import annotations

import argparse
import re
import sys

HEADINGS = (
    "What and why",
    "Mechanism",
    "Verification",
    "Risk and rollback",
    "Not covered",
    "Checklist",
)

HEADING_LINE = re.compile(r"^##[ \t]+(.+?)[ \t]*$")
ANY_HEADING = re.compile(r"^#{1,6}[ \t]+\S", re.MULTILINE)
CHECKED = re.compile(r"(?m)^[ \t]*[-*][ \t]+\[[xX]\][ \t]+\S")
UNCHECKED_ONLY = re.compile(r"^[ \t]*[-*][ \t]+\[[ \t]\]")
PLACEHOLDER = re.compile(
    r"\b(TODO|TBD|FIXME|XXX)\b|fill (?:this|me) in|describe (?:what|why|the change)",
    re.IGNORECASE,
)

#: A verification section needs a statement, not a restated heading: this floor rejects
#: "done" and "- [ ]" alone while leaving a one-line command and its result well clear.
VERIFICATION_FLOOR = 40


def split_sections(body: str) -> dict[str, str]:
    """`## Heading` -> text up to the next heading, first occurrence wins."""
    sections: dict[str, str] = {}
    current: str | None = None
    lines: list[str] = []
    for line in body.splitlines():
        match = HEADING_LINE.match(line)
        if match:
            if current is not None and current not in sections:
                sections[current] = "\n".join(lines).strip()
            current = match.group(1).strip()
            lines = []
        elif current is not None:
            lines.append(line)
        elif re.match(r"^#{1,6}[ \t]", line):
            current = None
    if current is not None and current not in sections:
        sections[current] = "\n".join(lines).strip()
    return sections


def findings(body: str) -> list[str]:
    """Every way the body breaks the template; empty means it passes."""
    body = body.replace("\r\n", "\n").replace("\r", "\n")
    if not body.strip():
        return ["the PR body is empty; describe the change with the pull request template"]
    sections = split_sections(body)
    out = [f"missing section: ## {name}" for name in HEADINGS if name not in sections]
    for name in HEADINGS:
        text = sections.get(name, "")
        placeholder = PLACEHOLDER.search(text)
        if placeholder:
            out.append(f"placeholder text in ## {name}: {placeholder.group(0)!r}")
        if not text.strip():
            out.append(f"## {name} is empty")
    verification = sections.get("Verification", "")
    substance = "\n".join(
        line for line in verification.splitlines() if not UNCHECKED_ONLY.match(line)
    ).strip()
    if verification.strip() and len(substance) < VERIFICATION_FLOOR:
        out.append(
            f"## Verification has no substance; name the command(s) and their results "
            f"({len(substance)} chars, the floor is {VERIFICATION_FLOOR})"
        )
    checklist = sections.get("Checklist", "")
    if checklist.strip() and not CHECKED.search(checklist):
        out.append("## Checklist has no ticked item; tick what you actually did")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--body-file", help="file holding the PR body; default is stdin")
    parser.add_argument("--quiet", action="store_true", help="print nothing on success")
    args = parser.parse_args(argv)

    try:
        if args.body_file:
            body = open(args.body_file, encoding="utf-8", errors="replace").read()
        else:
            body = sys.stdin.read()
    except OSError as exc:
        sys.stderr.write(f"check-pr-body: cannot read the body: {exc}\n")
        return 2

    problems = findings(body)
    if problems:
        sys.stderr.write("check-pr-body: the PR body does not follow the template:\n")
        for problem in problems:
            sys.stderr.write(f"  - {problem}\n")
        sys.stderr.write(
            "check-pr-body: use .github/pull_request_template.md; every section needs the "
            "real mechanism, the commands you ran, and what you did not verify.\n"
        )
        return 1
    if not args.quiet:
        print("check-pr-body: ok -- every section is present and substantive")
    return 0


if __name__ == "__main__":
    sys.exit(main())

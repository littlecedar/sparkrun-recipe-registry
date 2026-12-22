"""Audit and recover PRs closed by a merge-wait clock without conflict proof.

Audit is read-only: it finds ``pr.conflict_verdict`` closures that lacked
structured live conflict evidence, classifies the real blocker, checks landed
state and reports whether commits are still available from ``refs/pull/N/head``
or a preserved bundle.

Recovery is explicit per PR (never a silent bulk reopen): it fetches the old
head from the PR ref or a verified bundle, rebases it onto the base (using the
ledger resolver), gates it, pushes a recovery branch, opens a new PR referring
to the old one, links the owner, sets ``landing.state='awaiting_merge'`` and
queues a merge job.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any, Callable, Mapping

from autofactory import db as db_mod
from autofactory.db import FactoryDB
from autofactory.models import (
    Item,
    ItemKind,
    ItemStatus,
    Stage,
    Track,
    pr_slug,
    utc_now_iso,
)
from autofactory.pipeline import merge as merge_mod
from autofactory.pipeline import merge_blockers as mb

_PR_URL_RE = re.compile(r"https?://github\.com/[^/\s]+/[^/\s]+/pull/(\d+)", re.IGNORECASE)


def _git(cwd: Path, *args: str, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    import os

    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(
            ["git", *args], 1, "", f"{type(exc).__name__}: {exc}"
        )


def _bundle_for(
    state_dir: Path | None, number: int
) -> tuple[str, str]:
    """The preserved bundle path for a PR number, or ``("", "")``."""
    if state_dir is None:
        return "", ""
    folder = Path(state_dir) / "removed-branches"
    manifest = folder / "manifest.jsonl"
    if manifest.is_file():
        for line in manifest.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if int(entry.get("number") or 0) != int(number):
                continue
            path = str(entry.get("bundle_path") or "")
            if path and Path(path).is_file():
                return path, str(entry.get("head") or "")
    for candidate in sorted(folder.glob(f"{int(number)}-*.bundle")):
        if candidate.is_file():
            return str(candidate), ""
    return "", ""


def _patch_for(state_dir: Path | None, number: int) -> str:
    if state_dir is None:
        return ""
    folder = Path(state_dir) / "removed-branches"
    for candidate in (
        folder / f"pr-{int(number)}.patch",
        folder / f"{int(number)}.patch",
    ):
        if candidate.is_file():
            return str(candidate)
    return ""


def _ref_available(repo_dir: Path | None, remote: str, number: int) -> bool:
    if repo_dir is None:
        return False
    local = _git(repo_dir, "rev-parse", "--verify", "--quiet", f"refs/pull/{number}/head", timeout=20)
    if local.returncode == 0 and (local.stdout or "").strip():
        return True
    remote_check = _git(
        repo_dir, "ls-remote", remote, f"refs/pull/{number}/head", timeout=20
    )
    return remote_check.returncode == 0 and bool((remote_check.stdout or "").strip())


def _item_links_pr(item: Item, number: int) -> bool:
    if merge_mod.linked_pr_number(item) == number:
        return True
    spec = item.spec if isinstance(item.spec, dict) else {}
    landing = spec.get("landing") if isinstance(spec.get("landing"), dict) else {}
    return int(landing.get("pr_number") or 0) == number


def _record_for(db: FactoryDB, number: int) -> dict[str, Any] | None:
    rows = [
        row for row in db.list_pull_requests() if int(row.get("number") or 0) == int(number)
    ]
    rows.sort(key=lambda row: str(row.get("last_checked_at") or ""), reverse=True)
    return rows[0] if rows else None


def _clock_closure_event(db: FactoryDB, number: int) -> Any:
    events = [
        event
        for event in db.list_events(entity_type="pr", entity_id=str(number), limit=500)
        if event.event_type == "pr.conflict_verdict"
    ]
    return events[-1] if events else None


def _classify_closure(payload: Mapping[str, Any]) -> dict[str, Any]:
    blocker = payload.get("blocker")
    if isinstance(blocker, Mapping) and blocker.get("class"):
        return dict(blocker)
    reason = str(payload.get("blocked_reason") or payload.get("excerpt") or "")
    paths = [str(path) for path in payload.get("paths") or [] if str(path).strip()]
    step = "rebase" if ("conflict" in reason.lower() or "rebase" in reason.lower()) else (
        "local_gate" if "local gate" in reason.lower() else (
            "ci" if "ci " in reason.lower() or reason.lower().startswith("ci") else "wait"
        )
    )
    return mb.blocker_from_reason(
        reason,
        step=step,
        paths=paths,
        head_sha=str(payload.get("head_sha") or ""),
        base_sha=str(payload.get("base_sha") or ""),
    )


def audit_closed_merges(
    db: FactoryDB,
    *,
    state_dir: Path | None = None,
    repo_dir: Path | None = None,
    remote: str = "origin",
) -> dict[str, Any]:
    """Read-only audit of clock/non-conflict conflict-verdict closures."""
    events = db.list_recent_events(event_type="pr.conflict_verdict", limit=1000)
    records: list[dict[str, Any]] = []
    for event in events:
        payload = event.payload if isinstance(event.payload, dict) else {}
        number = int(payload.get("pr_number") or event.entity_id or 0)
        if number <= 0:
            continue
        verified = bool(payload.get("verified_conflict"))
        blocker = _classify_closure(payload)
        clock_only = list(payload.get("conditions") or []) == ["wait_deadline"]
        if verified and not clock_only and str(blocker.get("class") or "") == "conflict":
            continue
        record = _record_for(db, number)
        record_state = str((record or {}).get("state") or "")
        job = db.get_item(str(payload.get("merge_item_id") or f"item-merge-pr-{number}"))
        job_merge = merge_mod._merge_state(job) if job is not None else {}
        owner_id = str(
            payload.get("owner_item_id")
            or job_merge.get("source_item_id")
            or (record or {}).get("item_id")
            or ""
        )
        owner = db.get_item(owner_id) if owner_id else None
        if owner is None:
            for item in db.list_items(include_dismissed=True):
                if item.kind is not ItemKind.MERGE_PR and _item_links_pr(item, number):
                    owner = item
                    break
        landing = (
            (owner.spec or {}).get("landing")
            if owner is not None and isinstance(owner.spec, dict)
            else None
        )
        landing = landing if isinstance(landing, dict) else {}
        landed_state = str(landing.get("state") or "")
        if not landed_state and record_state == "merged":
            landed_state = "merged"
        if not landed_state and owner is not None and owner.status is ItemStatus.DONE:
            landed_state = "done_unverified"
        bundle_path, bundle_head = _bundle_for(state_dir, number)
        patch_path = _patch_for(state_dir, number)
        ref_available = _ref_available(repo_dir, remote, number)
        merged = record_state == "merged" or landed_state == "merged"
        closed = record_state == "closed" or (
            owner is not None
            and owner.status in {ItemStatus.DONE, ItemStatus.AWAITING_MERGE}
            and not merged
        )
        recoverable = not merged and (ref_available or bool(bundle_path) or bool(patch_path))
        records.append(
            {
                "pr_number": number,
                "closed_at": event.ts,
                "conditions": list(payload.get("conditions") or []),
                "blocker_class": str(blocker.get("class") or "unknown"),
                "blocked_reason": str(payload.get("blocked_reason") or "")[:500],
                "paths": list(blocker.get("paths") or []),
                "merge_item_id": job.id if job is not None else str(payload.get("merge_item_id") or ""),
                "owner_item_id": owner.id if owner is not None else owner_id,
                "owner_status": owner.status.value if owner is not None else "",
                "record_state": record_state or "missing",
                "landed_state": landed_state or "unknown",
                "merged": merged,
                "closed_unlanded": bool(closed and not merged),
                "needs_recovery": bool(closed and not merged),
                "ref_available": ref_available,
                "bundle_path": bundle_path,
                "bundle_head": bundle_head,
                "patch_path": patch_path,
                "recoverable": recoverable,
            }
        )
    records.sort(key=lambda row: row["pr_number"])
    return {
        "read_only": True,
        "count": len(records),
        "needs_recovery": sum(1 for row in records if row["needs_recovery"]),
        "recoverable": sum(1 for row in records if row["recoverable"]),
        "records": records,
    }


def _open_pr_with_gh(
    gh_bin: str,
    cwd: Path,
    *,
    branch: str,
    base: str,
    title: str,
    body: str,
    slug: str,
) -> tuple[str, str]:
    argv = [
        gh_bin or "gh", "pr", "create",
        "--head", branch, "--base", base,
        "--title", title, "--body", body,
    ]
    if slug:
        argv += ["--repo", slug]
    try:
        proc = subprocess.run(
            argv, cwd=str(cwd), capture_output=True, text=True, timeout=120, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "", f"{type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        return "", ((proc.stderr or "") + (proc.stdout or "")).strip()[:400]
    text = (proc.stdout or "").strip()
    match = _PR_URL_RE.search(text)
    if match:
        return match.group(0), ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines and _PR_URL_RE.search(lines[-1]):
        return lines[-1], ""
    return "", f"gh pr create returned no PR URL: {text[:200]}"


def _fetch_source(
    clone: Path,
    *,
    number: int,
    remote: str,
    state_dir: Path | None,
) -> tuple[str, str, str]:
    """Fetch the old head into ``refs/recovery/pr-N``; returns (ref, sha, origin)."""
    ref = f"refs/recovery/pr-{int(number)}"
    fetched = _git(clone, "fetch", remote, f"refs/pull/{int(number)}/head:{ref}")
    if fetched.returncode == 0:
        sha = _git(clone, "rev-parse", "--verify", ref)
        if sha.returncode == 0 and sha.stdout.strip():
            return ref, sha.stdout.strip(), "refs/pull/head"
    bundle_path, _head = _bundle_for(state_dir, number)
    if bundle_path:
        verify = _git(clone, "bundle", "verify", bundle_path)
        if verify.returncode == 0:
            heads = _git(clone, "bundle", "list-heads", bundle_path)
            lines = [line.split() for line in (heads.stdout or "").splitlines() if line.strip()]
            if lines and len(lines[0]) >= 2:
                bundle_ref = lines[0][1]
                got = _git(clone, "fetch", bundle_path, f"{bundle_ref}:{ref}")
                if got.returncode == 0:
                    sha = _git(clone, "rev-parse", "--verify", ref)
                    if sha.returncode == 0 and sha.stdout.strip():
                        return ref, sha.stdout.strip(), f"bundle:{bundle_path}"
    patch_path = _patch_for(state_dir, number)
    if patch_path:
        # A patch carries no commit metadata; create a recovery commit on top of
        # the base so the recovery branch has an explicit head.
        _git(clone, "checkout", "-B", f"recover-pr-{int(number)}", f"{remote}/main")
        applied = _git(clone, "apply", "--index", patch_path)
        if applied.returncode == 0:
            _git(clone, "config", "user.name", "autofactory")
            _git(clone, "config", "user.email", "autofactory@local")
            committed = _git(
                clone, "commit", "-m", f"Recover changes from closed PR #{int(number)}"
            )
            if committed.returncode == 0:
                sha = _git(clone, "rev-parse", "HEAD")
                return "HEAD", sha.stdout.strip(), f"patch:{patch_path}"
    return "", "", ""


def _recovery_branch_name(number: int, head_sha: str) -> str:
    return f"autofactory/recover-pr-{int(number)}-{head_sha[:8]}"


def recover_closed_pr(
    db: FactoryDB,
    pr_number: int,
    *,
    repo_dir: Path,
    state_dir: Path | None,
    base_branch: str = "main",
    remote: str = "origin",
    gh_bin: str = "gh",
    actor: str = "recovery",
    gate: Callable[[Path], tuple[bool | None, str]] | None = None,
    open_pr: Callable[[str, Path, int, str], tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Recover one explicitly named closed PR. Never runs as a bulk reopen."""
    number = int(pr_number or 0)
    if number <= 0:
        return {"ok": False, "pr_number": number, "blocker": "invalid_pr_number"}
    record = _record_for(db, number)
    record_state = str((record or {}).get("state") or "")
    event = _clock_closure_event(db, number)
    payload = event.payload if event is not None and isinstance(event.payload, dict) else {}
    job = db.get_item(str(payload.get("merge_item_id") or f"item-merge-pr-{number}"))
    job_merge = merge_mod._merge_state(job) if job is not None else {}
    owner_id = str(
        payload.get("owner_item_id")
        or job_merge.get("source_item_id")
        or (record or {}).get("item_id")
        or ""
    )
    owner = db.get_item(owner_id) if owner_id else None
    if owner is None:
        for item in db.list_items(include_dismissed=True):
            if item.kind is not ItemKind.MERGE_PR and _item_links_pr(item, number):
                owner = item
                break
    if record_state == "merged" or (
        owner is not None
        and isinstance((owner.spec or {}).get("landing"), dict)
        and str(owner.spec["landing"].get("state") or "") == "merged"
    ):
        return {
            "ok": True,
            "pr_number": number,
            "action": "already_merged",
            "new_pr_url": "",
            "new_pr_number": 0,
        }
    if owner is None:
        return {
            "ok": False,
            "pr_number": number,
            "blocker": "owner_unknown",
            "detail": "no owning item links the closed PR",
        }
    if repo_dir is None or not Path(repo_dir).exists():
        return {
            "ok": False,
            "pr_number": number,
            "blocker": "repo_unavailable",
            "detail": "no repository checkout is configured",
        }
    old_branch = str(
        job_merge.get("head_branch")
        or (record or {}).get("head_branch")
        or owner.pr_branch
        or ""
    )
    slug = pr_slug(str((record or {}).get("repo") or ""))
    if not slug and str((record or {}).get("repo") or ""):
        slug = str(record.get("repo"))
    if not slug:
        slug = pr_slug(str(job_merge.get("pr_url") or owner.pr_url or ""))
    gate_fn = gate or merge_mod._run_local_gate
    with tempfile.TemporaryDirectory(prefix=f"autofactory-recover-{number}-") as td:
        clone = Path(td) / "repo"
        cloned = _git(Path(td), "clone", "--no-hardlinks", str(repo_dir), str(clone))
        if cloned.returncode != 0:
            return {
                "ok": False,
                "pr_number": number,
                "blocker": "clone_failed",
                "detail": ((cloned.stderr or "") + (cloned.stdout or "")).strip()[:400],
            }
        _git(clone, "config", "user.name", "autofactory")
        _git(clone, "config", "user.email", "autofactory@local")
        _git(clone, "fetch", remote, f"+refs/heads/{base_branch}:refs/remotes/{remote}/{base_branch}")
        source_ref, source_sha, source_origin = _fetch_source(
            clone, number=number, remote=remote, state_dir=state_dir
        )
        if not source_sha:
            return {
                "ok": False,
                "pr_number": number,
                "blocker": "commits_unavailable",
                "detail": (
                    f"PR #{number} head is not fetchable from refs/pull/{number}/head "
                    "and no preserved bundle or patch exists"
                ),
                "source_checked": {
                    "refs_pull_head": False,
                    "bundle": _bundle_for(state_dir, number)[0],
                    "patch": _patch_for(state_dir, number),
                },
            }
        checkout = _git(clone, "checkout", "-B", f"recovery-pr-{number}", source_sha)
        if checkout.returncode != 0:
            return {
                "ok": False,
                "pr_number": number,
                "blocker": "checkout_failed",
                "detail": (checkout.stderr or checkout.stdout).strip()[:400],
            }
        base_ref = f"refs/remotes/{remote}/{base_branch}"
        base_sha = _git(clone, "rev-parse", base_ref).stdout.strip()
        proc = _git(clone, "rebase", base_ref)
        if proc.returncode != 0:
            ledger = merge_mod._ledger_resolve_rebase(
                clone,
                Path(repo_dir),
                base_ref=base_ref,
                head_sha=source_sha,
                base_sha=base_sha,
            )
            if not ledger.get("ok"):
                _git(clone, "rebase", "--abort")
                return {
                    "ok": False,
                    "pr_number": number,
                    "blocker": (
                        "ledger_verification_failed"
                        if ledger.get("kind") == "gate_policy"
                        else "recovery_conflict"
                    ),
                    "detail": str(ledger.get("detail") or "rebase conflict"),
                    "paths": list(ledger.get("paths") or []),
                }
        new_head = _git(clone, "rev-parse", "HEAD").stdout.strip()
        gate_ok, gate_detail = gate_fn(clone)
        if gate_ok is None:
            return {
                "ok": False,
                "pr_number": number,
                "blocker": "gate_interrupted",
                "detail": str(gate_detail)[:800],
            }
        if gate_ok is not True:
            return {
                "ok": False,
                "pr_number": number,
                "blocker": "gate_red",
                "detail": str(gate_detail)[:1200],
            }
        branch = _recovery_branch_name(number, new_head)
        pushed = _git(
            clone, "push", remote, f"HEAD:refs/heads/{branch}"
        )
        if pushed.returncode != 0:
            return {
                "ok": False,
                "pr_number": number,
                "blocker": "push_failed",
                "detail": ((pushed.stderr or "") + (pushed.stdout or "")).strip()[:400],
            }
        title = f"Recover PR #{number}: {owner.title}"[:200]
        body = (
            f"Recovered from closed PR #{number}. The earlier PR was closed by a "
            "merge-wait deadline without verified live conflict evidence.\n\n"
            f"Recovery branch `{branch}` at `{new_head[:12]}`, source `{source_origin}`.\n"
            f"Old branch: `{old_branch or 'unknown'}`.\n"
        )
        if open_pr is not None:
            new_url, pr_error = open_pr(branch, clone, number, body)
        else:
            new_url, pr_error = _open_pr_with_gh(
                gh_bin,
                clone,
                branch=branch,
                base=base_branch,
                title=title,
                body=body,
                slug=slug,
            )
        if not new_url:
            return {
                "ok": False,
                "pr_number": number,
                "blocker": "pr_open_failed",
                "detail": pr_error,
                "branch": branch,
                "head_sha": new_head,
            }
    match = _PR_URL_RE.search(new_url)
    new_number = int(match.group(1)) if match else 0
    now = utc_now_iso()
    landing = {
        "state": "awaiting_merge",
        "pr_url": new_url,
        "pr_number": new_number,
        "branch": branch,
        "head_sha": new_head,
        "base_sha": base_sha,
        "published_at": now,
        "source": "recovery",
        "recovered_from_pr": number,
        "recovery_source": source_origin,
        "needs_recovery": False,
    }
    spec = dict(owner.spec) if isinstance(owner.spec, dict) else {}
    spec["landing"] = landing
    target_stage = (
        Stage.INCLUSION_ASSESSMENT
        if owner.track is Track.PRODUCTION
        else Stage.VERIFYING
    )
    updated = owner
    try:
        if owner.status is ItemStatus.DONE:
            updated = db.transition_item(
                owner.id,
                to_stage=target_stage,
                to_status=ItemStatus.AWAITING_MERGE,
                expected_stage=owner.stage,
                expected_status=owner.status,
                expected_version=owner.version,
                updates={"spec": spec, "pr_url": new_url, "pr_branch": branch},
                actor=actor,
                reason=f"recovered closed PR #{number} as PR #{new_number}",
            )
        elif owner.status is ItemStatus.AWAITING_MERGE:
            updated = db.update_item(
                owner.id,
                expected_version=owner.version,
                actor=actor,
                spec=spec,
                pr_url=new_url,
                pr_branch=branch,
            )
        else:
            try:
                updated = db.transition_item(
                    owner.id,
                    to_stage=target_stage,
                    to_status=ItemStatus.AWAITING_MERGE,
                    expected_version=owner.version,
                    updates={"spec": spec, "pr_url": new_url, "pr_branch": branch},
                    actor=actor,
                    reason=f"recovered closed PR #{number} as PR #{new_number}",
                )
            except Exception:  # noqa: BLE001 - keep the landing evidence linked
                updated = db.update_item(
                    owner.id,
                    expected_version=owner.version,
                    actor=actor,
                    spec=spec,
                    pr_url=new_url,
                    pr_branch=branch,
                )
    except Exception as exc:  # noqa: BLE001 - PR already opened; report state
        return {
            "ok": False,
            "pr_number": number,
            "new_pr_url": new_url,
            "new_pr_number": new_number,
            "blocker": "owner_update_failed",
            "detail": f"{type(exc).__name__}: {exc}"[:300],
            "branch": branch,
            "head_sha": new_head,
        }
    try:
        db.record_published_pr(
            updated.id,
            new_url,
            branch=branch,
            commit_sha=new_head,
            base=base_branch,
        )
    except Exception:  # noqa: BLE001 - record is best effort after publish
        pass
    merge_job = None
    try:
        merge_job = db.request_pr_merge(
            new_number,
            requester=actor,
            source_item_id=updated.id,
            pr_url=new_url,
        )
    except Exception as exc:  # noqa: BLE001 - report open PR even if queue failed
        return {
            "ok": False,
            "pr_number": number,
            "new_pr_url": new_url,
            "new_pr_number": new_number,
            "blocker": "merge_job_failed",
            "detail": f"{type(exc).__name__}: {exc}"[:300],
            "branch": branch,
            "head_sha": new_head,
        }
    db.append_event(
        "pr",
        str(number),
        "pr.recovered_from_closed",
        actor=actor,
        payload={
            "pr_number": number,
            "old_pr_number": number,
            "new_pr_number": new_number,
            "new_pr_url": new_url,
            "branch": branch,
            "head_sha": new_head,
            "owner_item_id": updated.id,
            "merge_item_id": str((merge_job or {}).get("item_id") or ""),
            "source": source_origin,
        },
    )
    return {
        "ok": True,
        "pr_number": number,
        "new_pr_number": new_number,
        "new_pr_url": new_url,
        "branch": branch,
        "head_sha": new_head,
        "owner_item_id": updated.id,
        "merge_item_id": str((merge_job or {}).get("item_id") or ""),
        "source": source_origin,
    }

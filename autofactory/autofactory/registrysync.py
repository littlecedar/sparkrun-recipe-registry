"""Keep the configured registry clones current, and prove a fence's recipe is carried.

A named registry lives at ``~/.cache/sparkrun/registries/<name>`` on every host
that resolves ``@<registry>/...``: the head, which runs a fence's ``sparkrun
run``, and the daemon host, whose in-process listings read it.  The
``registry_sync`` task fast-forwards those clones — never reset, checkout,
stash, clean or force — and records one fact per target per pass.

A shallow clone cannot prove ancestry, so a plain ``merge --ff-only`` of a
fetched newer tip fails with "refusing to merge unrelated histories" even for a
true fast-forward.  The helper therefore tries the merge, then a bounded
``--deepen`` ladder, then ``--unshallow``, and only then classifies a refusal as
``diverged`` with both shas and ahead/behind counts.  Nothing is written by a
refusal.

The gate is content, never a timestamp: :func:`recipe_carrying_proof` runs on
the head, as the start's own ssh user and environment, and checks that
sparkrun's listing resolves the fence's ref to one file inside the head's clone
and that the file's sha256 equals the fence's recorded revision.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import shlex
import subprocess
from typing import Any, Callable, Mapping

from autofactory.config import FleetConfig, RegistrySyncConfig
from autofactory.fleet import RECIPE_REF_RE, pinned_sparkrun_env_prefix
from autofactory.scheduled import HandlerResult
from autofactory.ssh import SSHResult

LOGGER = logging.getLogger(__name__)

# The ref a run fetches into, outside every ref a person or a peer writes.
SYNC_REF = "refs/autofactory/registry-sync/{branch}"
# The fleet's one registry; t251's recipe fence derives the same ref from a path.
DEFAULT_REGISTRY = "littlecedar"

PROBE_TIMEOUT_S = 20.0
CREATE_TIMEOUT_S = 120.0
FETCH_TIMEOUT_S = 120.0
MERGE_TIMEOUT_S = 60.0
LIST_TIMEOUT_S = 30.0
HASH_TIMEOUT_S = 10.0
DEEPEN_STEP = 500
DEEPEN_ROUNDS = 8
DETAIL_LIMIT = 500
PROBE_MARK = "__REGISTRY_SYNC__"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

Run = Callable[[str, float], SSHResult]


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def _reason(res: SSHResult, fallback: str = "") -> str:
    """The first useful line of a failed call: stderr, then a failure line on stdout."""
    for text in (res.stderr or "", res.stdout or ""):
        for line in text.splitlines():
            clean = line.strip()
            if clean and (
                not fallback
                or "fail" in clean.lower()
                or "error" in clean.lower()
                or "not found" in clean.lower()
            ):
                return clean[:200]
    return fallback


def _local_cache_dir() -> Path:
    override = os.environ.get("SPARKRUN_CACHE_DIR")
    return Path(override).expanduser() if override else Path.home() / ".cache" / "sparkrun"


def local_clone_path(registry: str) -> Path:
    """The daemon host's own clone of one registry (sparkrun's cache layout)."""
    return _local_cache_dir() / "registries" / registry


def _local_run(command: str, timeout: float) -> SSHResult:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = subprocess.run(
            ["sh", "-c", command],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        return SSHResult(
            host="localhost",
            command=command,
            returncode=None,
            stdout=out,
            stderr="",
            transport_error=f"timed out after {timeout:.0f}s",
            timed_out=True,
        )
    except OSError as exc:
        return SSHResult(
            host="localhost",
            command=command,
            returncode=None,
            stdout="",
            stderr="",
            transport_error=f"{type(exc).__name__}: {exc}",
        )
    return SSHResult(
        host="localhost",
        command=command,
        returncode=proc.returncode,
        stdout=proc.stdout or "",
        stderr=proc.stderr or "",
    )


@dataclass(frozen=True)
class CloneTarget:
    """One clone to keep current: which registry, on which host, through which run."""

    registry: str
    kind: str  # "head" | "local"
    host: str
    env_prefix: str
    run: Run
    sparkrun_bin: str = "sparkrun"


def head_target(
    fleet_config: FleetConfig,
    registry: str,
    transport: Any,
    *,
    sparkrun_bin: str = "sparkrun",
) -> CloneTarget:
    """The head's clone, probed under the pinned ``HOME``/PATH boots use."""
    return CloneTarget(
        registry=registry,
        kind="head",
        host=fleet_config.head_node.host,
        env_prefix=pinned_sparkrun_env_prefix(fleet_config),
        run=lambda command, timeout: transport.run_head(command, timeout=timeout),
        sparkrun_bin=sparkrun_bin,
    )


def head_probe_target(transport: Any, registry: str) -> CloneTarget:
    """The head's clone as a fence start sees it: no ``HOME`` override."""
    return CloneTarget(
        registry=registry,
        kind="head",
        host=transport.fleet_config.head_node.host,
        env_prefix="",
        run=lambda command, timeout: transport.run_head(command, timeout=timeout),
    )


def local_target(registry: str) -> CloneTarget:
    """The daemon host's own clone; local sparkrun calls read it with no override."""
    return CloneTarget(
        registry=registry,
        kind="local",
        host="localhost",
        env_prefix="",
        run=_local_run,
    )


def _shell(target: CloneTarget, command: str) -> str:
    return f"{target.env_prefix}; {command}" if target.env_prefix else command


def _git(path: str, *args: str) -> str:
    return "git -C " + shlex.quote(path) + "".join(
        " " + shlex.quote(arg) for arg in args
    )


def _probe_script(registry: str) -> str:
    name = shlex.quote(registry)
    return (
        "base=${SPARKRUN_CACHE_DIR:-$HOME/.cache/sparkrun}; "
        f'p="$base/registries/{name}"; '
        f"echo {PROBE_MARK}; "
        'if [ ! -d "$p/.git" ]; then echo "state=absent"; echo "path=$p"; exit 0; fi; '
        'echo "state=present"; echo "path=$p"; '
        "if command -v sparkrun >/dev/null 2>&1; then echo 'sparkrun=yes'; "
        "else echo 'sparkrun=no'; fi; "
        'b=$(git -C "$p" symbolic-ref --short -q HEAD); echo "branch=$b"; '
        'h=$(git -C "$p" rev-parse HEAD 2>/dev/null); echo "head=$h"; '
        'st=$(git -C "$p" status --porcelain --untracked-files=no 2>/dev/null); '
        'echo "dirty=$(printf "%s\\n" "$st" | sed "/^$/d" | wc -l)"; '
        'echo "first=$(printf "%s\\n" "$st" | sed "/^$/d" | head -5 | tr "\\n" ";")"'
    )


def probe_clone(target: CloneTarget) -> dict[str, Any]:
    """One bounded call: the clone's path, branch, HEAD, tracked dirt and sparkrun."""
    out: dict[str, Any] = {
        "registry": target.registry,
        "kind": target.kind,
        "host": target.host,
        "path": "",
        "state": "unreadable",
        "branch": "",
        "head": "",
        "dirty": 0,
        "first": "",
        "sparkrun": False,
        "detail": "",
    }
    res = target.run(_shell(target, _probe_script(target.registry)), PROBE_TIMEOUT_S)
    if res.no_probe:
        out["detail"] = f"probe unreadable: {res.transport_error or 'no probe'}"
        return out
    if res.returncode != 0 or PROBE_MARK not in res.stdout:
        out["detail"] = f"probe failed: rc={res.returncode} {_reason(res)}".strip()
        return out
    fields: dict[str, str] = {}
    for line in res.stdout.split(PROBE_MARK, 1)[1].splitlines():
        key, sep, value = line.partition("=")
        if sep:
            fields[key.strip()] = value.strip()
    out["path"] = fields.get("path", "")
    out["sparkrun"] = fields.get("sparkrun") == "yes"
    state = fields.get("state", "")
    if state == "absent":
        out["state"] = "absent"
        return out
    if state != "present":
        out["detail"] = "probe answered no state"
        return out
    out["state"] = "present"
    out["branch"] = fields.get("branch", "")
    out["head"] = fields.get("head", "")
    out["first"] = fields.get("first", "")
    try:
        out["dirty"] = int(fields.get("dirty") or 0)
    except ValueError:
        out["dirty"] = 0
    if not out["head"]:
        out["state"] = "unreadable"
        out["detail"] = "present clone has no readable HEAD"
    return out


def _fact(target: CloneTarget) -> dict[str, Any]:
    return {
        "registry": target.registry,
        "kind": target.kind,
        "host": target.host,
        "path": "",
        "outcome": "failed",
        "head": "",
        "origin": "",
        "behind_by": 0,
        "advanced": 0,
        "dirty": 0,
        "detail": "",
    }


def _finish(fact: dict[str, Any], outcome: str, detail: str) -> dict[str, Any]:
    fact["outcome"] = outcome
    fact["detail"] = detail[:DETAIL_LIMIT]
    return fact


def _dirty_text(probe: Mapping[str, Any]) -> str:
    first = str(probe.get("first") or "")
    return f"{probe.get('dirty') or 0} paths ({first})" if first else f"{probe.get('dirty') or 0} paths"


def _run_git(target: CloneTarget, path: str, *args: str, timeout: float) -> SSHResult:
    return target.run(_shell(target, _git(path, *args)), timeout)


def _rev(target: CloneTarget, path: str, ref: str) -> str:
    res = _run_git(target, path, "rev-parse", "--verify", ref, timeout=MERGE_TIMEOUT_S)
    return res.stdout.strip() if res.ok else ""


def _is_shallow(target: CloneTarget, path: str) -> bool | None:
    res = _run_git(
        target, path, "rev-parse", "--is-shallow-repository", timeout=MERGE_TIMEOUT_S
    )
    if not res.ok:
        return None
    return res.stdout.strip() == "true"


def _left_right(target: CloneTarget, path: str, ref: str) -> tuple[int, int] | None:
    res = _run_git(
        target, path, "rev-list", "--left-right", "--count", f"HEAD...{ref}",
        timeout=MERGE_TIMEOUT_S,
    )
    if not res.ok:
        return None
    parts = res.stdout.split()
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        return None
    return int(parts[0]), int(parts[1])


def _count_between(target: CloneTarget, path: str, old: str, new: str) -> int:
    res = _run_git(
        target, path, "rev-list", "--count", f"{old}..{new}", timeout=MERGE_TIMEOUT_S
    )
    text = res.stdout.strip()
    return int(text) if res.ok and text.isdigit() else 0


def ensure_current(target: CloneTarget, *, branch: str = "main") -> dict[str, Any]:
    """Fast-forward one clone, or refuse with a stable reason and no write.

    Outcomes: ``ok`` (fast-forwarded), ``in_sync``, ``refused`` (detached, dirty
    or diverged) and ``failed`` (transport, fetch, create, or an unknown
    registry).  The returned fact is the shape ``registry_sync.synced`` records.
    """
    fact = _fact(target)
    probe = probe_clone(target)
    fact.update(path=probe["path"], dirty=probe["dirty"], head=probe["head"])
    if probe["state"] == "unreadable":
        return _finish(fact, "failed", probe["detail"] or "clone unreadable")

    if probe["state"] == "absent":
        create = target.run(
            _shell(
                target,
                f"{shlex.quote(target.sparkrun_bin)} registry update "
                f"{shlex.quote(target.registry)}",
            ),
            CREATE_TIMEOUT_S,
        )
        text = f"{create.stdout or ''}\n{create.stderr or ''}".lower()
        if create.no_probe:
            return _finish(fact, "failed", f"create unreadable: {create.transport_error}")
        if "not found" in text:
            return _finish(
                fact, "failed", f"unknown-registry:{target.registry}@{target.host}"
            )
        probe = probe_clone(target)
        fact.update(path=probe["path"], dirty=probe["dirty"], head=probe["head"])
        if probe["state"] != "present":
            return _finish(
                fact,
                "failed",
                f"create-failed: rc={create.returncode} ({_reason(create, 'clone still absent')})",
            )

    if probe["state"] != "present":
        return _finish(fact, "failed", probe["detail"] or "clone unreadable")
    if not probe["branch"]:
        return _finish(fact, "refused", f"detached:{probe['head'][:12]}")
    if probe["dirty"]:
        return _finish(fact, "refused", f"dirty:{_dirty_text(probe)}")

    path = probe["path"]
    restored = ""
    if probe["branch"] != branch:
        switch = _run_git(target, path, "switch", branch, timeout=MERGE_TIMEOUT_S)
        if not switch.ok:
            return _finish(
                fact,
                "failed",
                f"switch-failed: rc={switch.returncode} ({_reason(switch, 'no stderr')})",
            )
        restored = f"{probe['branch']}@{probe['head'][:12]}"
        probe = probe_clone(target)
        fact.update(path=probe["path"], head=probe["head"])
        if probe["state"] != "present" or not probe["branch"]:
            return _finish(fact, "failed", "probe-failed after branch restore")

    head = probe["head"]
    sync_ref = SYNC_REF.format(branch=branch)
    fetch = _run_git(
        target,
        path,
        "fetch",
        "origin",
        f"+refs/heads/{branch}:{sync_ref}",
        timeout=FETCH_TIMEOUT_S,
    )
    if not fetch.ok:
        return _finish(
            fact,
            "failed",
            f"fetch-failed: rc={fetch.returncode} ({_reason(fetch, 'no stderr')})",
        )
    tip = _rev(target, path, sync_ref)
    if not tip:
        return _finish(fact, "failed", f"tip-unreadable: {sync_ref}")
    fact["origin"] = tip

    def detail(text: str) -> str:
        return f"restored-from:{restored}; {text}" if restored else text

    if head == tip:
        return _finish(fact, "ok" if restored else "in_sync", detail(f"at {tip[:12]}"))

    merge = _run_git(target, path, "merge", "--ff-only", sync_ref, timeout=MERGE_TIMEOUT_S)
    if not merge.ok:
        # A depth-1 clone cannot prove ancestry; deepen in bounded rounds, then
        # unshallow so the ahead/behind counts are exact.
        for _ in range(DEEPEN_ROUNDS):
            if _is_shallow(target, path) is not True:
                break
            deep = _run_git(
                target,
                path,
                "fetch",
                f"--deepen={DEEPEN_STEP}",
                "origin",
                f"+refs/heads/{branch}:{sync_ref}",
                timeout=FETCH_TIMEOUT_S,
            )
            if not deep.ok:
                return _finish(
                    fact,
                    "failed",
                    f"deepen-failed: rc={deep.returncode} ({_reason(deep, 'no stderr')})",
                )
            merge = _run_git(
                target, path, "merge", "--ff-only", sync_ref, timeout=MERGE_TIMEOUT_S
            )
            if merge.ok:
                break
        if not merge.ok and _is_shallow(target, path) is True:
            unshallow = _run_git(
                target, path, "fetch", "--unshallow", "origin", timeout=FETCH_TIMEOUT_S
            )
            if unshallow.ok:
                merge = _run_git(
                    target, path, "merge", "--ff-only", sync_ref, timeout=MERGE_TIMEOUT_S
                )
        if not merge.ok:
            counts = _left_right(target, path, sync_ref)
            if counts is not None and counts[0] > 0:
                return _finish(
                    fact,
                    "refused",
                    f"diverged: head={head} tip={tip} ahead={counts[0]} behind={counts[1]}",
                )
            return _finish(
                fact,
                "failed",
                f"merge-failed: rc={merge.returncode} ({_reason(merge, 'no stderr')})",
            )

    # Exact after the ladder: a depth-1 clone could not count before it deepened.
    advanced = _count_between(target, path, head, tip)
    fact.update(head=tip, behind_by=advanced, advanced=advanced)
    return _finish(fact, "ok", detail(f"fast-forwarded {head[:12]}..{tip[:12]}"))


def _outcome_rank(outcome: str) -> int:
    return {"in_sync": 0, "ok": 1, "refused": 2}.get(outcome, 3)


def run_registry_sync(ctx: Any) -> HandlerResult:
    """One pass: keep every configured registry current on the head and here."""
    cfg = getattr(ctx, "registry_sync", None)
    if not isinstance(cfg, RegistrySyncConfig):
        return HandlerResult(
            "failed", "no-config: [registry_sync] is not in the scheduled context"
        )
    fleet = getattr(getattr(ctx, "cfg", None), "fleet", None)
    if fleet is None:
        return HandlerResult("failed", "no-fleet: no fleet config is loaded")
    transport = getattr(ctx, "transport", None)

    targets: list[CloneTarget] = []
    for registry in cfg.registries:
        if transport is not None:
            targets.append(head_target(fleet, registry, transport))
        if (local_clone_path(registry) / ".git").is_dir():
            # Never populate a cache on a machine that never read one.
            targets.append(local_target(registry))
    if not targets:
        return HandlerResult(
            "failed", "no-target: no head transport and no local registry clone"
        )

    facts = [ensure_current(target, branch=cfg.branch) for target in targets]
    payload = {"branch": cfg.branch, "at": _iso(ctx.clock()), "targets": facts}
    ctx.db.append_event(
        "scheduled_task", "registry_sync", "registry_sync.synced", payload=payload
    )
    worst = max(facts, key=lambda fact: _outcome_rank(str(fact["outcome"])))
    detail = "; ".join(
        f"{fact['kind']}:{fact['registry']}@{fact['host']} {fact['outcome']}"
        + (f" {fact['detail']}" if fact["detail"] else "")
        for fact in facts
    )
    return HandlerResult(str(worst["outcome"]), detail[:DETAIL_LIMIT])


def latest_sync_fact(db: Any) -> dict[str, Any] | None:
    """The newest ``registry_sync.synced`` payload, or ``None`` before the first pass."""
    events = db.list_recent_events(
        limit=1,
        entity_type="scheduled_task",
        entity_id="registry_sync",
        event_type="registry_sync.synced",
    )
    return events[0].payload if events else None


def fence_recipe_ref(spec: Mapping[str, Any]) -> str:
    """The ``@registry/name`` ref a sparkrun fence start resolves, or ``""``.

    t251 stores the repo-relative recipe path and derives the ref from its stem;
    a command-shaped record carries the ref in ``name`` or in its start command.
    """
    recipe = str(spec.get("recipe") or "").strip()
    name = str(spec.get("name") or "").strip()
    for value in (recipe, name):
        if value and RECIPE_REF_RE.fullmatch(value):
            return value
    if recipe:
        stem = recipe.rstrip("/").rsplit("/", 1)[-1]
        if stem.endswith(".yaml"):
            stem = stem[: -len(".yaml")]
        if stem:
            return f"@{DEFAULT_REGISTRY}/{stem}"
    refs: set[str] = set()
    for key in ("stop", "start"):
        refs |= set(RECIPE_REF_RE.findall(str(spec.get(key) or "")))
    return refs.pop() if len(refs) == 1 else ""


def _normalize_sha(value: str) -> str:
    text = value.strip().lower()
    if text.startswith("sha256:"):
        text = text[len("sha256:"):]
    return text if SHA256_RE.fullmatch(text) else ""


@dataclass(frozen=True)
class Proof:
    """Whether the head's clone carries the fence's recipe at its recorded revision."""

    ok: bool
    outcome: str
    detail: str
    path: str = ""
    recorded: str = ""
    found: str = ""


def recipe_carrying_proof(
    transport: Any, ref: str, recorded_revision: str
) -> Proof:
    """Prove, on the head as the start sees it, that the clone carries the recipe.

    Two bounded head calls after the clone probe: one ``sparkrun list`` (its own
    subpath and ambiguity rules) and one ``sha256sum``.  Never reads the daemon
    host's clone, and never lets "cannot tell" pass.
    """
    clean = ref.strip()
    if not RECIPE_REF_RE.fullmatch(clean):
        return Proof(False, "recipe-absent", f"not a registry ref: {ref!r}")
    registry = clean[1:].split("/", 1)[0]
    recorded = _normalize_sha(recorded_revision)
    if not recorded:
        return Proof(
            False,
            "recipe-revision-missing",
            f"the fence records no recipe_revision for {clean}",
        )
    probe = probe_clone(head_probe_target(transport, registry))
    if probe["state"] != "present":
        return Proof(
            False,
            "registry-clone-unreadable",
            probe["detail"] or f"no readable clone for registry {registry} on the head",
        )
    if not probe["sparkrun"]:
        return Proof(
            False,
            "registry-clone-unreadable",
            "sparkrun is not on the start's PATH on the head",
        )
    clone = str(probe["path"]).rstrip("/")

    listing = transport.run_head(
        f"sparkrun list {shlex.quote(clean)} --json", timeout=LIST_TIMEOUT_S
    )
    if listing.no_probe or listing.returncode != 0:
        return Proof(
            False,
            "registry-clone-unreadable",
            f"sparkrun list failed on the head: rc={listing.returncode} "
            f"{_reason(listing, listing.transport_error or 'no output')}",
            recorded=recorded,
        )
    try:
        entries = json.loads(listing.stdout or "[]")
    except ValueError:
        entries = None
    if not isinstance(entries, list):
        return Proof(
            False,
            "registry-clone-unreadable",
            "sparkrun list did not return a JSON list",
            recorded=recorded,
        )
    matches = [
        entry
        for entry in entries
        if isinstance(entry, dict) and str(entry.get("name") or "") == clean
    ]
    if not matches:
        return Proof(
            False, "recipe-absent", f"{clean} is not in the head's clone", recorded=recorded
        )
    if len(matches) > 1:
        return Proof(
            False,
            "recipe-ambiguous",
            f"{len(matches)} listings carry {clean}",
            recorded=recorded,
        )
    path = str(matches[0].get("path") or "")
    if not path.startswith(clone + "/"):
        return Proof(
            False,
            "recipe-absent",
            f"{clean} resolves outside the clone ({path or 'no path'})",
            path=path,
            recorded=recorded,
        )

    hashed = transport.run_head(
        f"sha256sum -- {shlex.quote(path)}", timeout=HASH_TIMEOUT_S
    )
    found = _normalize_sha((hashed.stdout or "").split()[0]) if hashed.ok else ""
    if not found:
        return Proof(
            False,
            "registry-clone-unreadable",
            f"cannot hash {path}: rc={hashed.returncode} "
            f"{_reason(hashed, hashed.transport_error or 'no output')}",
            path=path,
            recorded=recorded,
        )
    if found != recorded:
        # The audit caps at 300 chars, so the detail names short prefixes and
        # keeps the full shas on the Proof for the detector's evidence.
        return Proof(
            False,
            "recipe-revision-mismatch",
            f"recorded=sha256:{recorded[:16]} found=sha256:{found[:16]}",
            path=path,
            recorded=recorded,
            found=found,
        )
    return Proof(
        True, "carried", f"{path} at sha256:{found}", path=path, recorded=recorded, found=found
    )


HANDLERS = {"registry_sync": run_registry_sync}

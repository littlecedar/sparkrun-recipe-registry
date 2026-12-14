"""Resolve a fence's shipped recipe from sparkrun's catalog and this tree.

A recipe fence stores the repo-relative recipe path and the sha256 of the
file's bytes.  The menu of selectable arms is sparkrun's own catalog, never a
filesystem scan: the daemon asks ``sparkrun recipe list --registry littlecedar
--json`` and keeps only shipped arms.  Every resolution is fresh; the stored
revision is the approval watermark, so a re-pinned recipe raises the cutover
gate until the operator records a replacement.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
from pathlib import Path
import shlex
import subprocess
import time
from typing import Any, Callable, Mapping, Sequence

from autofactory.gaps import recipe_path_problem, recipe_ref, sparkrun_status_match

LOGGER = logging.getLogger(__name__)

#: The exact text a gated fence shows; the operator's next act is a replacement.
CUTOVER_GATE_TEXT = "RECIPE IN FENCE WILL BE REPLACED"
CATALOG_REGISTRY = "littlecedar"
CATALOG_ARGV: tuple[str, ...] = (
    "recipe",
    "list",
    "--registry",
    CATALOG_REGISTRY,
    "--json",
)
#: The clone marker sparkrun's summaries carry; the tail is the repo-relative path.
CLONE_MARK = f"/registries/{CATALOG_REGISTRY}/"
CATALOG_TIMEOUT_S = 30.0
CATALOG_TTL_S = 60.0
#: sparkrun's own stderr tail is what the operator reads on a failed listing.
DETAIL_LIMIT = 400

CatalogRunner = Callable[[Sequence[str], Path], tuple[int, str, str]]


class CatalogError(RuntimeError):
    """sparkrun's catalog cannot be read; the menu refuses rather than guessing."""

    reason = "catalog-unavailable"


class RecipeGate(RuntimeError):
    """The stored recipe no longer matches the tree; a cutover is required."""

    def __init__(self, detail: str) -> None:
        super().__init__(CUTOVER_GATE_TEXT)
        self.detail = detail


@dataclass(frozen=True)
class RecipeEntry:
    """One shipped arm as sparkrun lists it, mapped onto this checkout."""

    name: str
    path: str
    file: str = ""
    model: str = ""
    description: str = ""
    runtime: str = ""
    min_nodes: int = 0
    tp: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "file": self.file,
            "model": self.model,
            "description": self.description,
            "runtime": self.runtime,
            "min_nodes": self.min_nodes,
            "tp": self.tp,
        }


@dataclass(frozen=True)
class RecipeState:
    """A recipe record resolved against the tree at one instant."""

    path: str
    revision: str
    current_revision: str
    ok: bool = True
    detail: str = ""


_CACHE: dict[str, tuple[float, tuple[RecipeEntry, ...]]] = {}


def clear_catalog_cache() -> None:
    """Drop the per-process menu cache (tests and an explicit refresh)."""
    _CACHE.clear()


def _run_sparkrun(argv: Sequence[str], cwd: Path) -> tuple[int, str, str]:
    completed = subprocess.run(
        list(argv),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=CATALOG_TIMEOUT_S,
        check=False,
    )
    return completed.returncode, completed.stdout, completed.stderr


def _entry_path(raw: Any) -> str | None:
    """The repo-relative path a catalog summary names, or ``None`` when unmappable."""
    if not isinstance(raw, str) or CLONE_MARK not in raw:
        return None
    return raw.split(CLONE_MARK, 1)[1]


def sparkrun_catalog(
    repo_dir: Path | str | None,
    *,
    runner: CatalogRunner | None = None,
    refresh: bool = False,
    now: float | None = None,
) -> tuple[RecipeEntry, ...]:
    """The shipped arms sparkrun lists for this registry, mapped to this checkout.

    Fail closed: a non-zero exit, unparsable JSON, an unmappable path, or an
    empty menu raises :class:`CatalogError` with sparkrun's own stderr tail.  A
    successful listing is cached for :data:`CATALOG_TTL_S`; failures never are.
    An entry whose file is absent from the tree is dropped: the menu can only
    offer a recipe the checkout actually carries.
    """
    if repo_dir is None:
        raise CatalogError("no repo_dir is configured")
    root = Path(repo_dir)
    key = str(root)
    clock = time.monotonic() if now is None else now
    cached = _CACHE.get(key)
    if cached is not None and not refresh and cached[0] > clock:
        return cached[1]
    argv = ("sparkrun", *CATALOG_ARGV)
    run = runner or _run_sparkrun
    try:
        returncode, stdout, stderr = run(argv, root)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CatalogError(f"sparkrun could not run: {exc}") from exc
    if returncode != 0:
        tail = (stderr or stdout).strip()[-DETAIL_LIMIT:] or f"exit {returncode}"
        raise CatalogError(f"sparkrun recipe list exited {returncode}: {tail}")
    try:
        rows = json.loads(stdout)
    except ValueError as exc:
        raise CatalogError(f"sparkrun recipe list did not return JSON: {exc}") from exc
    if not isinstance(rows, list):
        raise CatalogError("sparkrun recipe list did not return a JSON array")
    entries: list[RecipeEntry] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise CatalogError(f"sparkrun listed a non-object entry: {row!r}")
        name = str(row.get("name") or "")
        filename = str(row.get("file") or "")
        if not name.startswith(f"@{CATALOG_REGISTRY}/") or filename.startswith("zz-"):
            continue
        path = _entry_path(row.get("path"))
        if path is None:
            raise CatalogError(
                f"sparkrun listed {name} outside the {CATALOG_REGISTRY} clone: "
                f"{row.get('path')!r}"
            )
        if recipe_path_problem(path):
            continue
        if not (root / path).is_file():
            LOGGER.info("catalog entry %s is not in the tree at %s; dropped", name, path)
            continue
        entries.append(
            RecipeEntry(
                name=name,
                path=path,
                file=filename,
                model=str(row.get("model") or ""),
                description=str(row.get("description") or ""),
                runtime=str(row.get("runtime") or ""),
                min_nodes=int(row.get("min_nodes") or 0),
                tp=int(row.get("tp") or 0),
            )
        )
    if not entries:
        raise CatalogError("sparkrun lists no shipped arm for this registry")
    entries.sort(key=lambda entry: entry.name)
    result = tuple(entries)
    _CACHE[key] = (clock + CATALOG_TTL_S, result)
    return result


def recipe_sha256(repo_dir: Path | str, recipe_path: str) -> str:
    """The sha256 of one recipe's bytes, or the gate when the file is not there."""
    problem = recipe_path_problem(recipe_path)
    if problem:
        raise RecipeGate(f"{problem}: {recipe_path}")
    target = Path(repo_dir) / recipe_path
    try:
        payload = target.read_bytes()
    except OSError as exc:
        raise RecipeGate(f"missing {recipe_path}: {exc}") from exc
    return hashlib.sha256(payload).hexdigest()


def recipe_status(repo_dir: Path | str | None, spec: Mapping[str, Any]) -> RecipeState:
    """Resolve a recipe record against the tree; any mismatch raises the gate.

    Missing path, an archived path, or a digest that differs from the stored
    approval watermark all raise :class:`RecipeGate` with its exact text.
    """
    path = str(spec.get("recipe") or "").strip()
    recorded = str(spec.get("recipe_revision") or "").strip()
    if repo_dir is None:
        raise RecipeGate("no repo_dir is configured")
    problem = recipe_path_problem(path)
    if problem:
        raise RecipeGate(f"{problem}: {path}")
    current = recipe_sha256(repo_dir, path)
    if current != recorded:
        raise RecipeGate(
            f"{path}: recorded {recorded[:12] or '(none)'}, tree has {current[:12]}"
        )
    return RecipeState(path=path, revision=recorded, current_revision=current)


def recipe_status_view(repo_dir: Path | str | None, spec: Mapping[str, Any]) -> dict[str, Any] | None:
    """The gate payload for one fence: ``None`` for a command-shaped workload."""
    if not spec.get("recipe"):
        return None
    path = str(spec.get("recipe") or "")
    recorded = str(spec.get("recipe_revision") or "")
    try:
        state = recipe_status(repo_dir, spec)
    except RecipeGate as exc:
        return {
            "ok": False,
            "path": path,
            "revision": recorded,
            "current_revision": None,
            "gate": CUTOVER_GATE_TEXT,
            "detail": exc.detail,
        }
    return {
        "ok": True,
        "path": state.path,
        "revision": state.revision,
        "current_revision": state.current_revision,
        "gate": "",
        "detail": "",
    }


def derive_workload(
    repo_dir: Path | str | None,
    spec: Mapping[str, Any],
    *,
    hosts: Sequence[str] = (),
) -> dict[str, Any]:
    """The command-shaped workload a recipe record stands for.

    ``repo_dir`` is accepted so a caller can pass the tree it means; the
    commands themselves name the recipe ref and the fence's own hosts, and the
    evidence checks come from :func:`autofactory.gaps.sparkrun_checks`.
    """
    del repo_dir  # the recipe ref is a pure function of the stored path
    path = str(spec.get("recipe") or "").strip()
    problem = recipe_path_problem(path)
    if problem:
        raise RecipeGate(f"{problem}: {path}")
    ref = recipe_ref(path)
    cluster = str(spec.get("cluster") or "").strip()
    if not cluster:
        raise RecipeGate("cluster-missing: the recipe workload names no cluster")
    flags = ""
    host_list = ",".join(host for host in hosts if host)
    if host_list:
        flags = f" -H {host_list}"
    flags += f" --cluster {cluster}"
    # The derived start launches by registry ref, so ``sparkrun status`` prints
    # that ref verbatim; a staged-path match would never match this fence's own
    # serve (the live line is ``Job: @littlecedar/<name>  [id]``).
    match = shlex.quote(sparkrun_status_match(ref))
    checks = {
        "gone_check": (
            'out=$(sparkrun status) || exit 1; '
            f'printf "%s\\n" "$out" | grep -qF -- {match} && exit 1; exit 0'
        ),
        "healthy_check": f"sparkrun status | grep -qF -- {match}",
    }
    effective: dict[str, Any] = {
        "kind": "sparkrun",
        "name": ref,
        "stop": f"sparkrun stop {ref}{flags}",
        "start": f"sparkrun run {ref}{flags}",
        **checks,
        "recipe": path,
        "recipe_revision": str(spec.get("recipe_revision") or "").strip(),
        "cluster": cluster,
    }
    if spec.get("port") is not None:
        # The API rank binds the recorded port, and it is the first fence host.
        # The probe is the endpoint, never container state: the keeper is PID 1,
        # so a dead serve still reads `Up` (plan, "Deleted candidate").
        port = spec["port"]
        host = host_list.split(",")[0] if host_list else "127.0.0.1"
        endpoint = f"http://{host}:{port}/v1/models"
        effective["port"] = port
        effective["healthy_check"] = f"curl -fsS --max-time 5 {endpoint}"
        # Positive gone-check: exit 0 with empty output only when the endpoint is
        # down; an answer is printed, which the stop path reads as a holder.
        effective["gone_check"] = (
            f"curl -fsS --max-time 5 {endpoint} && printf 'endpoint answers\\n'; exit 0"
        )
    return effective


def pending_cutover(
    recipe_path: str, revision: str, cluster: str, *, apply: str = "next_gap"
) -> dict[str, str]:
    """The pending row one recorded replacement stores on its own fence."""
    return {
        "recipe": recipe_path,
        "recipe_revision": revision,
        "cluster": cluster,
        "apply": apply,
    }

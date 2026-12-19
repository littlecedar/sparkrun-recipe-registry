"""Executable container images: anonymous registry reads, a leased GB10 build, publish, pin.

The factory builds its own runtime images. This module is the mechanism behind an
``asset_acquisition`` gate that carries a ``kind: build`` requirement:

  1. discover what the registry already holds, anonymously (``ghcr.io`` pull token,
     ``/v2/<org>/<package>/tags/list``, ``HEAD .../manifests/<tag>``) and reuse a tag
     whose digest the item's recipe already names;
  2. otherwise lease exactly one free node (no active lease, fence, running container
     or unhealthy row), upload the item's checkout, and run the repo's documented
     ``docker build`` line for ``linux/arm64``;
  3. push, capture the digest, make a new package public, and prove the image is
     anonymously pullable with the repo's mandated probe (anonymous token 200 plus a
     manifest inspect under an empty ``DOCKER_CONFIG``);
  4. pin the captured digest into the recipe and record a receipt carrying the build log.

The org package list (``gh api /orgs/<org>/packages``) needs ``read:packages``, which
this fleet's token does not have. That is a clear, actionable note, never a silent
empty list: discovery falls back to the packages the repo itself references.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from autofactory.commit_message import pin_commit
from autofactory.db import FactoryDB
from autofactory.fleet import FleetProbeError, list_running_containers
from autofactory.leases import LeaseManager
from autofactory.models import AssetAcquisitionError, LeasePurpose, redact_secrets
from autofactory.ssh import (
    SSHResult,
    SSHTransport,
    remote_shell_path,
    validate_remote_stage_path,
)

GHCR_HOST = "ghcr.io"
DEFAULT_ORG = "littlecedar"
BUILD_PLATFORM = "linux/arm64"
DEFAULT_MIN_FREE_GB = 30
DEFAULT_REMOTE_STAGE = "~/.local/share/autofactory-stage"
BUILD_REQUIREMENT_KIND = "build"
# The scope the package API needs; named in every actionable failure.
PACKAGE_WRITE_SCOPE = "write:packages"
PACKAGE_READ_SCOPE = "read:packages"

_IMAGE_RE = re.compile(
    r"^(?P<registry>[a-z0-9.-]+)/(?P<org>[A-Za-z0-9._-]+)/(?P<package>[A-Za-z0-9._/-]+)"
    r"(?::(?P<tag>[A-Za-z0-9._-]{1,128}))?"
    r"(?:@(?P<digest>sha256:[0-9a-f]{64}))?$"
)
_TAG_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,214}$")
_DOCKERFILE_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
_BUILD_ARG_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CONTAINER_LINE_RE = re.compile(r"^(?P<indent>[ \t]*container:[ \t]*)(?P<ref>\S+)[ \t]*$", re.M)
_DIGEST_OUTPUT_RE = re.compile(r"^digest: (sha256:[0-9a-f]{64})$", re.M)
_GHCR_REF_RE = re.compile(
    r"ghcr\.io/(?P<org>[A-Za-z0-9._-]+)/(?P<package>[a-z0-9][a-z0-9._-]{0,214})"
)


class ContainerBuildError(AssetAcquisitionError):
    """Raised when a build requirement cannot be satisfied."""


@dataclass(frozen=True)
class ImageRef:
    """One parsed ``registry/org/package[:tag][@digest]`` reference."""

    registry: str
    org: str
    package: str
    tag: str = ""
    digest: str = ""

    @property
    def base(self) -> str:
        return f"{self.registry}/{self.org}/{self.package}"

    @property
    def ref(self) -> str:
        text = f"{self.base}:{self.tag}" if self.tag else self.base
        return f"{text}@{self.digest}" if self.digest else text


def parse_image_ref(text: str) -> ImageRef | None:
    """Return the parsed reference, or ``None`` when ``text`` is not a registry image."""
    value = str(text or "").strip()
    match = _IMAGE_RE.match(value)
    if not match:
        return None
    package = match.group("package").strip("/")
    if not package or "/" in package:
        # Nested repositories are legal in OCI, but this fleet's packages are flat.
        return None
    return ImageRef(
        registry=match.group("registry"),
        org=match.group("org"),
        package=package,
        tag=match.group("tag") or "",
        digest=match.group("digest") or "",
    )


def recipe_container_ref(text: str) -> ImageRef | None:
    """Return the ``container:`` reference a recipe carries, if any."""
    match = _CONTAINER_LINE_RE.search(text)
    return parse_image_ref(match.group("ref")) if match else None


@dataclass(frozen=True)
class BuildSpec:
    """The exact build a requirement asks for; every field is validated on entry."""

    package: str
    dockerfile: str
    tag: str
    org: str = DEFAULT_ORG
    context: str = "."
    build_args: tuple[tuple[str, str], ...] = ()
    recipe_path: str = ""
    platform: str = BUILD_PLATFORM
    min_free_gb: int = DEFAULT_MIN_FREE_GB

    @property
    def base(self) -> str:
        return f"{GHCR_HOST}/{self.org}/{self.package}"

    @property
    def ref(self) -> str:
        return f"{self.base}:{self.tag}"

    @classmethod
    def from_requirement(cls, requirement: Mapping[str, Any], *, org: str = DEFAULT_ORG) -> "BuildSpec":
        """Validate one structured ``kind: build`` requirement.

        A requirement that only says "build the image" is not executable; the
        failure names every missing key instead of guessing.
        """
        raw_package = str(requirement.get("package") or "").strip()
        image = parse_image_ref(str(requirement.get("image") or "").strip())
        if not raw_package and image is not None:
            raw_package = image.package
        dockerfile = str(requirement.get("dockerfile") or "").strip()
        tag = str(requirement.get("tag") or "").strip()
        recipe_path = str(requirement.get("recipe_path") or "").strip()
        context = str(requirement.get("context") or ".").strip() or "."
        missing = [
            name
            for name, value in (
                ("package (or image)", raw_package),
                ("dockerfile", dockerfile),
                ("tag", tag),
            )
            if not value
        ]
        if missing:
            raise ContainerBuildError(
                "build requirement is not executable; missing "
                + ", ".join(missing)
                + ". Name package, dockerfile, tag and recipe_path."
            )
        if not _PACKAGE_RE.match(raw_package):
            # A full image ref (e.g. one stored by an older fit payload) is not a
            # package name; the factory prepends ghcr.io/<org>/, so normalize it.
            parsed = parse_image_ref(raw_package)
            if parsed is not None:
                raw_package = parsed.package
        if not _PACKAGE_RE.match(raw_package):
            raise ContainerBuildError(f"invalid container package name: {raw_package!r}")
        if not _DOCKERFILE_RE.match(dockerfile) or ".." in dockerfile.split("/"):
            raise ContainerBuildError(f"invalid dockerfile path: {dockerfile!r}")
        if not _TAG_RE.match(tag):
            raise ContainerBuildError(f"invalid image tag: {tag!r}")
        if recipe_path and (".." in recipe_path.split("/") or recipe_path.startswith("/")):
            raise ContainerBuildError(f"invalid recipe path: {recipe_path!r}")
        if ".." in context.split("/"):
            raise ContainerBuildError(f"invalid build context: {context!r}")
        raw_args = requirement.get("build_args") or {}
        if not isinstance(raw_args, Mapping):
            raise ContainerBuildError("build_args must be an object of NAME: value")
        build_args: list[tuple[str, str]] = []
        for key, value in raw_args.items():
            name = str(key)
            if not _BUILD_ARG_RE.match(name):
                raise ContainerBuildError(f"invalid build argument name: {name!r}")
            build_args.append((name, str(value)))
        min_free = requirement.get("min_free_gb", DEFAULT_MIN_FREE_GB)
        try:
            min_free_gb = int(min_free)
        except (TypeError, ValueError) as exc:
            raise ContainerBuildError(f"min_free_gb must be an integer: {min_free!r}") from exc
        return cls(
            package=raw_package,
            dockerfile=dockerfile,
            tag=tag,
            org=str(requirement.get("org") or org),
            context=context,
            build_args=tuple(sorted(build_args)),
            recipe_path=recipe_path,
            min_free_gb=max(min_free_gb, 1),
        )


def docker_build_command(spec: BuildSpec) -> str:
    """The repo's documented build line: arm64, the Dockerfile, the pushed tag, repo root."""
    argv = ["docker", "build", "--platform", spec.platform]
    for key, value in spec.build_args:
        argv.extend(["--build-arg", f"{key}={value}"])
    argv.extend(["-f", spec.dockerfile, "-t", spec.ref, spec.context])
    return " ".join(shlex.quote(part) for part in argv)


def docker_push_command(spec: BuildSpec) -> str:
    return f"docker push {shlex.quote(spec.ref)}"


@dataclass(frozen=True)
class KnownImage:
    """A tag the registry already holds, with the anonymous evidence that it exists."""

    ref: ImageRef
    digest: str
    public: bool
    reason: str = ""


@dataclass
class ContainerBuildOutcome:
    """Everything one build requirement produced, ready for a receipt and a pin."""

    spec: BuildSpec
    digest: str
    node_id: str = ""
    reused: bool = False
    log_path: str = ""
    pinned_paths: tuple[str, ...] = ()
    pin_commit: str = ""
    receipt_id: str = ""
    notes: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Anonymous registry client
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


def _header(headers: Mapping[str, str], name: str) -> str:
    """HTTP header lookup is case-insensitive; GHCR sends a lower-case digest name."""
    wanted = name.lower()
    for key, value in headers.items():
        if str(key).lower() == wanted:
            return str(value)
    return ""


class RegistryError(RuntimeError):
    """The registry could not be read (network or protocol failure)."""


def _urllib_http(url: str, headers: Mapping[str, str], method: str) -> HttpResponse:
    request = urllib.request.Request(url, headers=dict(headers), method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return HttpResponse(response.status, dict(response.headers), response.read())
    except urllib.error.HTTPError as exc:
        return HttpResponse(exc.code, dict(exc.headers or {}), exc.read() or b"")
    except (urllib.error.URLError, OSError) as exc:
        raise RegistryError(f"{method} {url}: {exc}") from exc


_HTTP = Callable[[str, Mapping[str, str], str], HttpResponse]
MANIFEST_ACCEPT = (
    "application/vnd.oci.image.index.v1+json,"
    "application/vnd.oci.image.manifest.v1+json,"
    "application/vnd.docker.distribution.manifest.list.v2+json,"
    "application/vnd.docker.distribution.manifest.v2+json"
)


class RegistryClient:
    """Read-only GHCR access with anonymous tokens only."""

    def __init__(self, *, http: _HTTP | None = None, host: str = GHCR_HOST) -> None:
        self._http = http or _urllib_http
        self.host = host
        self._tokens: dict[str, tuple[str, int]] = {}

    def pull_token(self, org: str, package: str) -> tuple[str, int]:
        key = f"{org}/{package}"
        if key not in self._tokens:
            url = f"https://{self.host}/token?scope=repository:{key}:pull"
            response = self._http(url, {}, "GET")
            token = ""
            if response.status == 200:
                try:
                    token = str(json.loads(response.body).get("token") or "")
                except (ValueError, AttributeError):
                    token = ""
            self._tokens[key] = (token, response.status)
        return self._tokens[key]

    def tags(self, org: str, package: str) -> tuple[dict[str, str], str]:
        """Return ``tag -> digest`` for every tag, or ``({}, reason)`` when unreadable."""
        token, status = self.pull_token(org, package)
        if not token:
            return {}, f"anonymous pull token answered {status}"
        listing = self._http(
            f"https://{self.host}/v2/{org}/{package}/tags/list?n=1000",
            {"Authorization": f"Bearer {token}"},
            "GET",
        )
        if listing.status == 404:
            return {}, "package or tags absent"
        if listing.status != 200:
            return {}, f"tags/list answered {listing.status}"
        try:
            names = list(json.loads(listing.body).get("tags") or [])
        except (ValueError, AttributeError) as exc:
            raise RegistryError(f"tags/list for {org}/{package} is not JSON: {exc}") from exc
        digests: dict[str, str] = {}
        for tag in names:
            if not _TAG_RE.match(str(tag)):
                continue
            digest = self.digest(org, package, str(tag), token)
            if digest:
                digests[str(tag)] = digest
        return digests, ""

    def digest(self, org: str, package: str, tag: str, token: str = "") -> str:
        if not token:
            token, status = self.pull_token(org, package)
            if not token:
                return ""
        response = self._http(
            f"https://{self.host}/v2/{org}/{package}/manifests/{tag}",
            {"Authorization": f"Bearer {token}", "Accept": MANIFEST_ACCEPT},
            "HEAD",
        )
        if response.status != 200:
            return ""
        return _header(response.headers, "Docker-Content-Digest")

    def public(self, ref: ImageRef) -> tuple[bool, str]:
        """The mandated anonymous probe's remote half: token 200 plus a manifest HEAD."""
        token, status = self.pull_token(ref.org, ref.package)
        if status != 200:
            return False, f"anonymous pull token answered {status}"
        if not token:
            return False, "anonymous pull token was empty"
        target = ref.tag or ref.digest
        if not target:
            return False, "reference names neither a tag nor a digest"
        digest = self.digest(ref.org, ref.package, target, token)
        if not digest:
            return False, f"anonymous manifest HEAD for {target} failed"
        if ref.digest and digest != ref.digest:
            return False, f"tag {target} resolves {digest}, recipe pins {ref.digest}"
        return True, digest


# ---------------------------------------------------------------------------
# Known packages
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RegistryDiscovery:
    """The org packages this run could see, and why the list is partial when it is."""

    packages: dict[str, dict[str, str]] = field(default_factory=dict)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"packages": {k: dict(v) for k, v in self.packages.items()}, "note": self.note}


Runner = Callable[..., Any]


def _run(argv: list[str], timeout: float = 60.0) -> Any:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)


def _completed_failed(result: Any) -> bool:
    return int(getattr(result, "returncode", 1) or 0) != 0


def org_packages(org: str, *, gh_bin: str = "gh", runner: Runner = _run) -> tuple[list[str], str]:
    """List the org's container packages, or return the exact scope GitHub asked for."""
    try:
        result = runner(
            [
                gh_bin,
                "api",
                f"/orgs/{org}/packages?package_type=container",
                "--jq",
                ".[].name",
            ]
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], f"cannot run {gh_bin}: {exc}"
    if _completed_failed(result):
        detail = redact_secrets((getattr(result, "stderr", "") or "").strip())
        if "read:packages" in detail or "403" in detail or "404" in detail:
            return [], (
                f"gh token lacks the `{PACKAGE_READ_SCOPE}` scope, so the org package list "
                f"is unreadable ({detail.splitlines()[0][:200] if detail else 'HTTP 403'}); "
                "discovery falls back to the packages the repo references, read anonymously"
            )
        return [], f"gh package list failed: {detail[:300]}"
    names = [line.strip() for line in (getattr(result, "stdout", "") or "").splitlines() if line.strip()]
    return names, ""


def packages_referenced_in_tree(source_dir: Path, org: str) -> list[str]:
    """Every ``ghcr.io/<org>/<package>`` the checkout's recipes name, sorted and unique."""
    found: set[str] = set()
    recipes = source_dir / "recipes"
    roots = [recipes] if recipes.is_dir() else [source_dir]
    for root in roots:
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix not in {".yaml", ".yml", ".md", ".sh"}:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for match in _GHCR_REF_RE.finditer(text):
                if match.group("org") == org:
                    found.add(match.group("package"))
    return sorted(found)


def discover_registry(
    source_dir: Path,
    org: str,
    registry: RegistryClient,
    *,
    gh_bin: str = "gh",
    runner: Runner = _run,
    extra_packages: tuple[str, ...] = (),
) -> RegistryDiscovery:
    """The org's packages and their tags, through the API when licensed and the repo otherwise."""
    listed, note = org_packages(org, gh_bin=gh_bin, runner=runner)
    candidates = sorted(set(listed) | set(packages_referenced_in_tree(source_dir, org)) | set(extra_packages))
    packages: dict[str, dict[str, str]] = {}
    for package in candidates:
        tags, reason = registry.tags(org, package)
        if tags:
            packages[package] = tags
        elif reason and not note:
            note = reason
    return RegistryDiscovery(packages=packages, note=note)


# ---------------------------------------------------------------------------
# Recipe pin
# ---------------------------------------------------------------------------


def pin_image_reference(text: str, spec: BuildSpec, digest: str) -> tuple[str, str]:
    """Replace exactly one ``container:`` line with ``base:tag@digest``; error otherwise."""
    if not re.match(r"^sha256:[0-9a-f]{64}$", digest):
        raise ContainerBuildError(f"refusing to pin a non-digest: {digest!r}")
    matches = list(_CONTAINER_LINE_RE.finditer(text))
    if len(matches) != 1:
        raise ContainerBuildError(
            f"recipe must carry exactly one container: line to pin, found {len(matches)}"
        )
    match = matches[0]
    current = parse_image_ref(match.group("ref"))
    if current is None or current.package != spec.package:
        raise ContainerBuildError(
            f"recipe container reference {match.group('ref')!r} does not name {spec.base}"
        )
    reference = f"{spec.base}:{spec.tag}@{digest}"
    replacement = f"{match.group('indent')}{reference}"
    return text[: match.start()] + replacement + text[match.end() :], reference


# ---------------------------------------------------------------------------
# The build
# ---------------------------------------------------------------------------


class ContainerImageBuilder:
    """One leased build, publish, visibility fix, anonymous gate, and pin."""

    def __init__(
        self,
        *,
        db: FactoryDB,
        transport: SSHTransport,
        lease_manager: LeaseManager,
        receipts_root: Path,
        org: str = DEFAULT_ORG,
        gh_bin: str = "gh",
        registry: RegistryClient | None = None,
        runner: Runner = _run,
        lease_ttl_s: float = 6 * 3600.0,
        remote_stage_dir: str = DEFAULT_REMOTE_STAGE,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db = db
        self.transport = transport
        self.lease_manager = lease_manager
        self.receipts_root = receipts_root
        self.org = org
        self.gh_bin = gh_bin
        self.registry = registry or RegistryClient()
        self.runner = runner
        self.lease_ttl_s = lease_ttl_s
        # Validate once: a relative or unsafe stage dir must fail at construction,
        # not after a node has been leased. Every remote command derives its path
        # expression from ``remote_shell_path`` on this one value.
        self.remote_stage_dir = validate_remote_stage_path(remote_stage_dir)
        remote_shell_path(self.remote_stage_dir)
        self.clock = clock

    # -- discovery ---------------------------------------------------------

    def known_image(
        self, spec: BuildSpec, source_dir: Path, tags: dict[str, str] | None = None
    ) -> KnownImage | None:
        """A registry tag the recipe already names, verified anonymously."""
        recipe = spec.recipe_path or ""
        text = ""
        if recipe:
            path = source_dir / recipe
            if path.is_file():
                text = path.read_text(encoding="utf-8")
        ref = recipe_container_ref(text) if text else None
        if ref is not None:
            if ref.package != spec.package or (ref.tag and ref.tag != spec.tag):
                return None
        if tags is None:
            tags, reason = self.registry.tags(spec.org, spec.package)
        else:
            reason = ""
        if spec.tag not in tags:
            return None
        digest = tags[spec.tag]
        anonymous, why = self.registry.public(
            ImageRef(registry=GHCR_HOST, org=spec.org, package=spec.package, tag=spec.tag, digest=digest)
        )
        return KnownImage(
            ref=ImageRef(
                registry=GHCR_HOST,
                org=spec.org,
                package=spec.package,
                tag=spec.tag,
                digest=digest,
            ),
            digest=digest,
            public=anonymous,
            reason=why or reason,
        )

    # -- build -------------------------------------------------------------

    def build(
        self,
        item: Any,
        spec: BuildSpec,
        *,
        source_dir: Path,
        workspace: Any | None = None,
        stage_run_id: str | None = None,
        actor: str = "runtime",
    ) -> ContainerBuildOutcome:
        source = Path(source_dir)
        dockerfile = source / spec.dockerfile
        if not dockerfile.is_file():
            raise ContainerBuildError(
                f"build requirement names {spec.dockerfile}, which {source} does not hold"
            )
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.clock()))
        notes: list[str] = []
        discovery = discover_registry(
            source,
            spec.org,
            self.registry,
            gh_bin=self.gh_bin,
            runner=self.runner,
            extra_packages=(spec.package,),
        )
        if discovery.note:
            notes.append(discovery.note)
        known = self.known_image(spec, source, discovery.packages.get(spec.package, {}))
        if known is not None:
            if not known.public:
                notes.append(self._ensure_public(spec, known.digest, node=None, actor=actor))
            digest = known.digest
            probe_log = self.receipts_root / item.id / f"probe-{spec.package}-{stamp}.log"
            probe_log.parent.mkdir(parents=True, exist_ok=True)
            self._anonymous_probe(None, spec, digest, probe_log)
            pinned, commit = self._pin_for_reuse(item, spec, source, digest, workspace)
            commit = self._verified_pin_commit(item, source, commit)
            receipt = self._receipt(
                item,
                spec,
                digest,
                node_id="",
                log_path=str(probe_log),
                reused=True,
                stage_run_id=stage_run_id,
                actor=actor,
            )
            self._record_asset(
                item,
                spec,
                digest,
                source=source,
                node_id="",
                log_path=str(probe_log),
                receipt_id=receipt,
                reused=True,
                pinned_paths=pinned,
                pin_commit=commit,
            )
            return ContainerBuildOutcome(
                spec=spec,
                digest=digest,
                node_id="",
                reused=True,
                log_path=str(probe_log),
                pinned_paths=pinned,
                pin_commit=commit,
                receipt_id=receipt,
                notes=tuple(notes),
            )

        lease, node = self._lease_free_node(item, actor=actor)
        remote_dir = f"{self.remote_stage_dir}/builds/{item.id}-{stamp}"
        log_path = self.receipts_root / item.id / f"build-{spec.package}-{stamp}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._preflight_disk(node, spec)
            self._upload_context(node, source, remote_dir, item_id=item.id, actor=actor)
            build_out = self._run_remote(node, docker_build_command(spec), remote_dir, 6 * 3600.0)
            self._write_log(log_path, build_out, "build")
            if not build_out.ok:
                raise ContainerBuildError(
                    f"docker build failed on {node.node_id} (rc={build_out.returncode}); "
                    f"log: {log_path}",
                    returncode=build_out.returncode,
                    detail=(build_out.stderr or build_out.stdout)[-4000:],
                )
            push_out = self._run_remote(
                node, docker_push_command(spec), remote_dir, 2 * 3600.0
            )
            self._write_log(log_path, push_out, "push", append=True)
            if not push_out.ok:
                raise ContainerBuildError(
                    f"docker push failed on {node.node_id} (rc={push_out.returncode}); "
                    f"log: {log_path}",
                    returncode=push_out.returncode,
                    detail=(push_out.stderr or push_out.stdout)[-4000:],
                )
            digest = self._push_digest(node, push_out.stdout, spec)
            notes.append(self._ensure_public(spec, digest, node=node, actor=actor))
            self._anonymous_probe(node, spec, digest, log_path)
            pinned, commit = self._pin_for_reuse(item, spec, source, digest, workspace)
            commit = self._verified_pin_commit(item, source, commit)
            receipt = self._receipt(
                item,
                spec,
                digest,
                node_id=node.node_id,
                log_path=str(log_path),
                reused=False,
                stage_run_id=stage_run_id,
                actor=actor,
            )
            self._record_asset(
                item,
                spec,
                digest,
                source=source,
                node_id=node.node_id,
                log_path=str(log_path),
                receipt_id=receipt,
                reused=False,
                pinned_paths=pinned,
                pin_commit=commit,
            )
            return ContainerBuildOutcome(
                spec=spec,
                digest=digest,
                node_id=node.node_id,
                log_path=str(log_path),
                pinned_paths=pinned,
                pin_commit=commit,
                receipt_id=receipt,
                notes=tuple(note for note in notes if note),
            )
        finally:
            self._cleanup_remote(node, remote_dir)
            try:
                self.lease_manager.release(
                    lease.id, actor=actor, reason=f"container build finished for {item.id}"[:300]
                )
            except Exception as exc:  # noqa: BLE001 - the lease stays held, fail closed
                self.db.append_event(
                    "lease",
                    lease.id,
                    "lease.release_failed",
                    actor=actor,
                    payload={"item_id": item.id, "error": redact_secrets(str(exc))[:500]},
                )

    # -- node placement ----------------------------------------------------

    def _lease_free_node(self, item: Any, *, actor: str):
        unhealthy = {
            node.node_id
            for node in self.db.list_nodes()
            if getattr(node, "health", "unknown") not in {"healthy", "unknown"}
        }
        held = {
            nid
            for lease in self.db.list_active_leases()
            for nid in lease.node_ids
        }
        live: dict[str, list[str]] = {}
        fleet = self.transport.fleet_config
        for node in fleet.nodes:
            if node.node_id in held or node.node_id in unhealthy:
                continue
            try:
                names = list_running_containers(node, self.transport)
            except FleetProbeError as exc:
                # An unprobeable node is not free: never build on a guess.
                unhealthy.add(node.node_id)
                self.db.append_event(
                    "node",
                    node.node_id,
                    "build.node_unprobeable",
                    actor=actor,
                    payload={"item_id": item.id, "error": redact_secrets(str(exc))[:500]},
                )
                continue
            if names:
                live[node.node_id] = names
        try:
            lease = self.lease_manager.acquire_for_shape(
                1,
                holder=f"build:{item.id}",
                purpose=LeasePurpose.BUILD,
                ttl_s=self.lease_ttl_s,
                item_id=item.id,
                unhealthy_nodes=unhealthy,
                live_containers_by_node=live,
                reason=f"container build for {item.id}",
                actor=actor,
            )
        except Exception as exc:
            raise ContainerBuildError(
                f"no free GB10 node is available for the build ({redact_secrets(str(exc))[:300]})"
            ) from exc
        node = fleet.node_by_id(lease.node_ids[0])
        return lease, node

    def _preflight_disk(self, node: Any, spec: BuildSpec) -> None:
        # The build writes to Docker's storage and receives the context under $HOME.
        res = self.transport.run(
            node,
            "df -Pk /var/lib/docker \"$HOME\" | "
            "awk 'NR>1{if(min==\"\"||$4<min)min=$4}END{print min}'",
            timeout=30.0,
        )
        free_kb = 0
        if res.ok:
            try:
                free_kb = int(res.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                free_kb = 0
        if not res.ok or free_kb < spec.min_free_gb * 1024 * 1024:
            raise ContainerBuildError(
                f"{node.node_id} has {free_kb // (1024 * 1024)} GiB free under /tmp "
                f"(build needs {spec.min_free_gb} GiB, probe rc={res.returncode})"
            )

    # -- transport ---------------------------------------------------------

    def _upload_context(
        self, node: Any, source: Path, remote_dir: str, *, item_id: str, actor: str
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="autofactory-build-ctx-") as td:
            stage = Path(td)
            _stage_build_context(source, stage)
            res = self.transport.upload_bundle(
                stage, f"{remote_dir}/", node=node, timeout=30 * 60.0
            )
        if not res.ok:
            raise ContainerBuildError(
                f"cannot upload the build context to {node.node_id} "
                f"(rc={res.returncode}): {(res.stderr or res.transport_error or '')[:800]}"
            )

    def _run_remote(self, node: Any, command: str, remote_dir: str, timeout: float) -> SSHResult:
        # ``remote_shell_path`` expands a leading ``~/`` to "$HOME"; a bare
        # `shlex.quote` would single-quote the tilde and `cd` would fail.
        return self.transport.run(
            node, f"cd {remote_shell_path(remote_dir)} && {command}", timeout=timeout
        )

    def _write_log(self, path: Path, res: SSHResult, label: str, *, append: bool = False) -> None:
        with path.open("a" if append else "w", encoding="utf-8") as handle:
            handle.write(f"## {label} rc={res.returncode}\n")
            if res.stdout:
                handle.write(res.stdout)
                if not res.stdout.endswith("\n"):
                    handle.write("\n")
            if res.stderr:
                handle.write("## stderr\n")
                handle.write(res.stderr)
                if not res.stderr.endswith("\n"):
                    handle.write("\n")

    def _cleanup_remote(self, node: Any, remote_dir: str) -> None:
        try:
            self.transport.run(node, f"rm -rf {remote_shell_path(remote_dir)}", timeout=120.0)
        except Exception:  # noqa: BLE001 - cleanup must never mask the build outcome
            pass

    # -- digest ------------------------------------------------------------

    def _push_digest(self, node: Any, push_stdout: str, spec: BuildSpec) -> str:
        match = _DIGEST_OUTPUT_RE.search(push_stdout or "")
        if match:
            return match.group(1)
        res = self.transport.run(
            node, f"docker manifest inspect -v {shlex.quote(spec.ref)}", timeout=120.0
        )
        digest = _manifest_digest(res.stdout) if res.ok else ""
        if not digest:
            raise ContainerBuildError(
                f"docker push produced no digest for {spec.ref} and manifest inspect failed "
                f"(rc={res.returncode})"
            )
        return digest

    # -- visibility + anonymous gate --------------------------------------

    def _ensure_public(
        self, spec: BuildSpec, digest: str, *, node: Any | None, actor: str
    ) -> str:
        """Make the package public; succeed when it already is; else fail with the scope."""
        ref = ImageRef(
            registry=GHCR_HOST, org=spec.org, package=spec.package, tag=spec.tag, digest=digest
        )
        already, why = self.registry.public(ref)
        if already:
            return ""
        result = self.runner(
            [
                self.gh_bin,
                "api",
                "--method",
                "PATCH",
                f"/orgs/{spec.org}/packages/container/{spec.package}",
                "-f",
                "visibility=public",
            ]
        )
        detail = redact_secrets((getattr(result, "stderr", "") or "").strip())
        if not _completed_failed(result):
            self.db.append_event(
                "package",
                f"{spec.org}/{spec.package}",
                "package.visibility_public",
                actor=actor,
                payload={"tag": spec.tag, "digest": digest},
            )
            return ""
        # The package may have become public by another path; never fail on a
        # refusal alone. The anonymous probe below is the authority.
        now_public, probe = self.registry.public(ref)
        if now_public:
            return ""
        raise ContainerBuildError(
            f"{spec.org}/{spec.package} is not anonymously pullable ({probe}; before the "
            f"visibility fix: {why}). The gh token cannot change package visibility: it "
            f"needs the `{PACKAGE_WRITE_SCOPE}` scope and package admin. Grant it with "
            f"`gh auth refresh -s {PACKAGE_READ_SCOPE},{PACKAGE_WRITE_SCOPE}` "
            f"(HTTP detail: {detail.splitlines()[0][:200] if detail else 'refused'})"
        )

    def _anonymous_probe(self, node: Any | None, spec: BuildSpec, digest: str, log_path: Path) -> None:
        """The repo's mandated probe, run on the node: empty DOCKER_CONFIG, no credentials."""
        pinned = f"{spec.base}:{spec.tag}@{digest}"
        command = (
            'cfg=$(mktemp -d /tmp/anon-probe.XXXXXX) && '
            'DOCKER_CONFIG="$cfg" docker manifest inspect ' + shlex.quote(pinned) + ' >/dev/null; '
            'rc=$?; rm -rf "$cfg"; exit $rc'
        )
        if node is None:
            res = self.transport.run_head(command, timeout=300.0)
        else:
            res = self.transport.run(node, command, timeout=300.0)
        self._write_log(log_path, res, "anonymous-probe", append=True)
        if not res.ok:
            detail = (res.stderr or res.stdout).strip()
            raise ContainerBuildError(
                f"anonymous pull probe failed for {pinned} (rc={res.returncode}): "
                f"{detail[-300:]} "
                f"log: {log_path}",
                returncode=res.returncode,
                detail=detail[-2000:],
            )

    # -- pin and receipt ---------------------------------------------------

    def _pin_for_reuse(
        self,
        item: Any,
        spec: BuildSpec,
        source: Path,
        digest: str,
        workspace: Any | None,
    ) -> tuple[tuple[str, ...], str]:
        try:
            return self._pin(item, spec, source, digest, workspace)
        except Exception as exc:  # noqa: BLE001 - the digest is captured; the pin can retry
            raise ContainerBuildError(
                f"{spec.ref} is pushed as {digest} but the recipe pin failed: "
                f"{str(exc)[:600]}. The digest is recorded on the item; retry the pin "
                "without rebuilding.",
                detail=str(exc)[:4000],
            ) from exc

    def _pin(
        self,
        item: Any,
        spec: BuildSpec,
        source: Path,
        digest: str,
        workspace: Any | None,
    ) -> tuple[tuple[str, ...], str]:
        if not spec.recipe_path or workspace is None:
            # Without a branch checkout and workspace there is nothing to commit; the
            # digest still lands on the item so the authoring turn can pin it.
            return (), ""
        path = source / spec.recipe_path
        if not path.is_file():
            return (), ""
        text = path.read_text(encoding="utf-8")
        updated, _replacement = pin_image_reference(text, spec, digest)
        path.write_text(updated, encoding="utf-8")
        commit = workspace.commit_and_push(
            paths=[spec.recipe_path],
            message=pin_commit(
                recipe_path=spec.recipe_path,
                package=spec.package,
                tag=spec.tag,
                digest=digest,
                base=spec.base,
            ),
        )
        return (spec.recipe_path,), commit

    def _verified_pin_commit(self, item: Any, source: Path, sha: str) -> str:
        """Record a pin commit only when it is a real, reachable object.

        The build asset is provenance, so a value that is not an object in the
        checkout (or not an ancestor of its HEAD) is rejected, recorded as absent,
        and surfaced as a diagnostic event. An upstream build argument is *not*
        validated here: it names another repository by design.
        """
        candidate = str(sha or "").strip()
        if not candidate:
            return ""
        if not re.match(r"^[0-9a-f]{40}$", candidate):
            self._reject_commit(item, candidate, "not a full 40-hex commit")
            return ""
        for argv in (
            ["git", "-C", str(source), "cat-file", "-e", f"{candidate}^{{commit}}"],
            ["git", "-C", str(source), "merge-base", "--is-ancestor", candidate, "HEAD"],
        ):
            try:
                proc = subprocess.run(
                    argv, capture_output=True, text=True, timeout=30, check=False
                )
            except (OSError, subprocess.SubprocessError) as exc:
                self._reject_commit(item, candidate, f"git probe failed: {exc}")
                return ""
            if proc.returncode != 0:
                self._reject_commit(
                    item, candidate, (proc.stderr or proc.stdout).strip()[:300] or "git refused"
                )
                return ""
        return candidate

    def _reject_commit(self, item: Any, candidate: str, why: str) -> None:
        self.db.append_event(
            "item",
            item.id,
            "build.pin_commit_rejected",
            actor="build",
            payload={"candidate": candidate[:120], "reason": why[:300]},
        )

    def _record_asset(
        self,
        item: Any,
        spec: BuildSpec,
        digest: str,
        *,
        source: Path,
        node_id: str,
        log_path: str,
        receipt_id: str,
        reused: bool,
        pinned_paths: tuple[str, ...],
        pin_commit: str,
    ) -> None:
        """Record what the build consumed, not a post-build commit in a provenance slot."""
        current = self.db.get_item(item.id)
        if current is None:
            return
        dockerfile = source / spec.dockerfile
        dockerfile_sha, dockerfile_size = _sha256_file(dockerfile)
        spec_block = dict(current.spec or {})
        assets = dict(spec_block.get("assets") or {})
        builds = list(assets.get("container_builds") or [])
        builds.append(
            {
                "package": spec.package,
                "image": spec.base,
                "tag": spec.tag,
                "digest": digest,
                "dockerfile": {
                    "path": spec.dockerfile,
                    "sha256": dockerfile_sha,
                    "bytes": dockerfile_size,
                },
                "build_args": dict(spec.build_args),
                "platform": spec.platform,
                "context": spec.context,
                "node": node_id,
                "log_path": log_path,
                "receipt_id": receipt_id,
                "reused": reused,
                "pinned_paths": list(pinned_paths),
                "pin_commit": pin_commit,
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock())),
            }
        )
        assets["container_builds"] = builds[-10:]
        spec_block["assets"] = assets
        try:
            self.db.update_item(
                current.id, expected_version=current.version, spec=spec_block, actor="build"
            )
        except Exception as exc:  # noqa: BLE001 - the receipt still records the digest
            self.db.append_event(
                "item",
                current.id,
                "build.asset_record_failed",
                actor="build",
                payload={"package": spec.package, "digest": digest, "error": str(exc)[:300]},
            )

    def _receipt(
        self,
        item: Any,
        spec: BuildSpec,
        digest: str,
        *,
        node_id: str,
        log_path: str,
        reused: bool,
        stage_run_id: str | None,
        actor: str,
    ) -> str:
        receipt = self.db.create_receipt(
            item_id=item.id,
            recipe_path=spec.recipe_path or item.recipe_path or spec.package,
            hosts=[node_id] if node_id else [],
            boot_verdict="reused" if reused else "built",
            receipt_dir=str(Path(log_path).parent) if log_path else "",
            stage_run_id=stage_run_id,
            image_digest=digest,
            serve_logs=[log_path] if log_path else [],
            metrics_status={
                "package": spec.package,
                "tag": spec.tag,
                "image": spec.ref,
                "platform": spec.platform,
                "anonymous": True,
                "reused": reused,
            },
            actor=actor,
        )
        return receipt.id


def _sha256_file(path: Path) -> tuple[str, int]:
    """The bytes the build consumed: the Dockerfile's sha256 and size."""
    try:
        data = path.read_bytes()
    except OSError:
        return "", 0
    return hashlib.sha256(data).hexdigest(), len(data)


def _manifest_digest(raw: str) -> str:
    """Find the arm64 manifest digest in ``docker manifest inspect -v`` output."""
    try:
        data = json.loads(raw)
    except ValueError:
        return ""

    def walk(value: Any) -> str:
        if isinstance(value, dict):
            descriptor = value.get("Descriptor")
            if isinstance(descriptor, dict) and descriptor.get("digest"):
                platform = descriptor.get("platform") or {}
                if platform.get("architecture") == "arm64":
                    return str(descriptor["digest"])
            for child in value.values():
                found = walk(child)
                if found:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = walk(child)
                if found:
                    return found
        return ""

    digest = walk(data)
    return digest if re.match(r"^sha256:[0-9a-f]{64}$", digest) else ""


_CONTEXT_SKIP = {".git", "__pycache__", ".scratch", "node_modules", ".venv", ".mypy_cache", ".ruff_cache"}


def _stage_build_context(source: Path, dest: Path) -> None:
    """Hardlink the checkout into a staging tree without VCS or cache directories."""
    for dirpath, dirnames, filenames in os.walk(source):
        dirnames[:] = sorted(name for name in dirnames if name not in _CONTEXT_SKIP)
        rel_dir = Path(dirpath).relative_to(source)
        target_dir = dest / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in filenames:
            src = Path(dirpath) / name
            if src.is_symlink() or not src.is_file():
                continue
            try:
                os.link(src, target_dir / name)
            except OSError:
                shutil.copy2(src, target_dir / name)
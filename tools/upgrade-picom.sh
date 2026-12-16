#!/usr/bin/env bash
# upgrade-picom.sh --image picom|aneda --host <build-node>
#   [--ref <release-tag|full-sha>] [--dry-run] [--print-fingerprint]
#
# Builds the dsgb10 (Picom v2.0) image natively on one arm64 GB10 node, publishes
# it to ghcr, proves it is anonymously pullable, and only then moves the pins that
# name the image. The build node is an argument: a tracked file carries no address.
#
# The fixed tag ghcr.io/littlecedar/<pkg>:ds41f-<short7> is the state. A re-run
# reclassifies: already at target (no-op), resume (the tag or the registry already
# holds this fingerprint and commit), or build. The fingerprint is sha256 over the
# sorted sha256sum lines of the Dockerfile plus every patch its `COPY ... /tmp/`
# line names -- the same formula Dockerfile.<image>-ds41f recomputes in its build
# stage, so a series that changed can never ship under a pin that did not.
#
# Exit: 0 done/no-op; 2 refused (usage, preflight, resolve, pin mismatch);
#       3 build/probe; 4 push/anonymous gate.
set -euo pipefail

REPO_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
RECIPES="$REPO_ROOT/recipes/ds4"
GHCR=ghcr.io/littlecedar
MIN_FREE_GB=30
LOCK="${TMPDIR:-/tmp}/upgrade-picom.lock"
STARTED=$(date +%s)

usage() {
  sed -n '2,4p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

refuse() { printf 'upgrade-picom: refused: %s\n' "$*" >&2; exit 2; }
fail_build() { printf 'upgrade-picom: build/probe failed: %s\n' "$*" >&2; exit 3; }
fail_gate() { printf 'upgrade-picom: push/gate failed: %s\n' "$*" >&2; exit 4; }
note() { printf 'upgrade-picom: %s\n' "$*"; }

IMAGE=
HOST=
REF=
DRY_RUN=0
PRINT_F=0
while [ $# -gt 0 ]; do
  case $1 in
    --image) [ $# -ge 2 ] || refuse "--image needs an argument"; IMAGE=$2; shift 2 ;;
    --host) [ $# -ge 2 ] || refuse "--host needs an argument"; HOST=$2; shift 2 ;;
    --ref) [ $# -ge 2 ] || refuse "--ref needs an argument"; REF=$2; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --print-fingerprint) PRINT_F=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) refuse "unknown argument: $1" ;;
  esac
done

case "$IMAGE" in
  picom)
    PKG=dgx-picom-ds41f
    DOCKERFILE=Dockerfile.picom-ds41f
    REF_VAR=PICOM_REF
    UPSTREAM_REPO=Picom-code/pico-dgx-ds4
    UPSTREAM_BRANCH=main
    VERSION_FILE=
    RECIPE_FILES=(
      deepseek-v4.1-flash-1017-picom-tp4-1m.yaml
      deepseek-v4.1-flash-1017-picom-tp4-1m-oea.yaml
    )
    ;;
  aneda)
    PKG=aneda
    DOCKERFILE=Dockerfile.aneda-ds41f
    REF_VAR=ANEDA_REF
    UPSTREAM_REPO=littlecedar/aneda
    UPSTREAM_BRANCH=aneda-v2.0
    # Aneda is tagged by its own semver file (track-the-upstream-base: major and
    # minor follow upstream, patch counts this registry's rebuilds).
    VERSION_FILE="$RECIPES/aneda.version"
    RECIPE_FILES=(
      deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml
      deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml
      deepseek-v4.1-flash-1214-aneda-tp4-1m.yaml
      deepseek-v4.1-flash-1214-aneda-tp4-1m-oea.yaml
    )
    ;;
  '') refuse "--image picom|aneda is required" ;;
  *) refuse "unknown image: $IMAGE" ;;
esac
README="$RECIPES/README.md"
TAG_BASE="$GHCR/$PKG"

# --------------------------------------------------------------------------
# The image version: Aneda's one-line semver file is its tag and its label.
# --------------------------------------------------------------------------
image_version() {
  [ -n "$VERSION_FILE" ] || return 0
  [ -f "$VERSION_FILE" ] || refuse "$VERSION_FILE does not exist (the aneda image is tagged by it)"
  local lines value
  lines=$(grep -c '' "$VERSION_FILE" || true)
  value=$(sed -n '1p' "$VERSION_FILE")
  if ! { [ "$lines" -eq 1 ] \
        && printf '%s' "$value" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$'; }; then
    refuse "$VERSION_FILE must hold exactly one line matching ^[0-9]+\\.[0-9]+\\.[0-9]+$, found $lines line(s): $value"
  fi
  printf '%s\n' "$value"
}

# --------------------------------------------------------------------------
# The fingerprint: one formula, shared with the Dockerfile's build stage.
# --------------------------------------------------------------------------
fingerprint() {  # $1 = Dockerfile basename inside recipes/ds4
  local names f d
  names=$( { printf '%s\n' "$1"
             sed -n 's/^COPY \(.*\.patch.*\) \/tmp\/$/\1/p' "$RECIPES/$1" | tr ' ' '\n'; } \
           | LC_ALL=C sort )
  printf '%s\n' "$names" | grep -q '\.patch$' \
    || refuse "$1 has no 'COPY <patches> /tmp/' line: an empty series cannot be fingerprinted"
  # The pin sites are written after the build: normalize the ref value and the
  # fixed tag so the pinned Dockerfile keeps the fingerprint its image carries.
  # Without this a re-run classifies build after every pin (the label names the
  # bytes the image was built from, not the bytes the pin wrote afterwards).
  d=$( sed -E 's/^(ARG (ANEDA|PICOM)_REF=)[0-9a-f]{40}$/\1/; s/ds41f-[0-9a-f]{7,}/ds41f-/g' \
         "$RECIPES/$1" | sha256sum | cut -d' ' -f1 )
  [ -n "$d" ] || refuse "cannot normalize $1 for the fingerprint"
  # shellcheck disable=SC2086  # the names must split into argv: one file per word
  f=$( cd "$RECIPES" && {
         for n in $names; do
           if [ "$n" = "$1" ]; then printf '%s  %s\n' "$d" "$n"; else sha256sum "$n"; fi
         done
       } 2>/dev/null | sha256sum | cut -d' ' -f1 ) \
    || refuse "cannot hash the fingerprint inputs for $1 (a named file is missing?)"
  [ -n "$f" ] || refuse "cannot recompute the fingerprint for $1"
  printf '%s\n' "$f"
}

if [ "$PRINT_F" -eq 1 ]; then
  fingerprint "$DOCKERFILE"
  exit 0
fi

# --------------------------------------------------------------------------
# Registry reads: anonymous token, arm64 manifest, config labels, tag digest.
# --------------------------------------------------------------------------
ghcr() {  # ghcr labels <ref> | ghcr digest <ref>
  python3 - "$@" <<'PY'
import json
import sys
import urllib.request

mode, ref = sys.argv[1], sys.argv[2]
host, _, rest = ref.partition("/")
if "@" in rest:
    pkg, refpart = rest.split("@", 1)
else:
    pkg, _, refpart = rest.partition(":")
INDEX = ("application/vnd.oci.image.index.v1+json,"
         "application/vnd.docker.distribution.manifest.list.v2+json")
MANIFEST = ("application/vnd.oci.image.manifest.v1+json,"
            "application/vnd.docker.distribution.manifest.v2+json")


def fetch(url, accept, method="GET"):
    req = urllib.request.Request(
        url, method=method,
        headers={"Authorization": "Bearer " + token, "Accept": accept})
    return urllib.request.urlopen(req, timeout=120)


with urllib.request.urlopen(
        f"https://{host}/token?scope=repository:{pkg}:pull", timeout=60) as resp:
    token = json.load(resp)["token"]

if mode == "digest":
    resp = fetch(f"https://{host}/v2/{pkg}/manifests/{refpart}", INDEX + "," + MANIFEST,
                 method="HEAD")
    print(resp.headers.get("Docker-Content-Digest", ""))
    raise SystemExit(0)

with fetch(f"https://{host}/v2/{pkg}/manifests/{refpart}", INDEX + "," + MANIFEST) as resp:
    raw = json.load(resp)
if "manifests" in raw:
    chosen = next((m for m in raw["manifests"]
                   if (m.get("platform") or {}).get("os") == "linux"
                   and (m.get("platform") or {}).get("architecture") == "arm64"), None)
    if chosen is None:
        raise SystemExit(f"no linux/arm64 manifest in {ref}")
    with fetch(f"https://{host}/v2/{pkg}/manifests/{chosen['digest']}", MANIFEST) as resp:
        raw = json.load(resp)
with fetch(f"https://{host}/v2/{pkg}/blobs/{raw['config']['digest']}",
           "application/octet-stream") as resp:
    config = json.load(resp)
labels = (config.get("config") or {}).get("Labels") or {}
for key in ("littlecedar.build-sha",
            "org.opencontainers.image.description",
            "org.opencontainers.image.licenses",
            "org.opencontainers.image.version"):
    print(labels.get(key, ""))
PY
}

# --------------------------------------------------------------------------
# Sites: what the pin manifest names for this image.
# --------------------------------------------------------------------------
read_sites() {
  local refs=() digests=() unique
  mapfile -t refs < <(sed -n "s/^ARG ${REF_VAR}=//p" "$RECIPES/$DOCKERFILE")
  [ "${#refs[@]}" -eq 2 ] \
    || refuse "$DOCKERFILE must carry exactly two 'ARG ${REF_VAR}=' sites, found ${#refs[@]}"
  S_REF=${refs[0]}
  [ "${refs[1]}" = "$S_REF" ] \
    || refuse "the two 'ARG ${REF_VAR}=' sites disagree: ${refs[0]} vs ${refs[1]}"
  printf '%s' "$S_REF" | grep -Eq '^[0-9a-f]{40}$' \
    || refuse "$DOCKERFILE names a ref that is not a full 40-hex sha: $S_REF"
  S_TAG=$(grep -Eo 'ds41f-[0-9a-f]{7,}' "$RECIPES/$DOCKERFILE" | head -n 1 | cut -d- -f2)
  [ -n "$S_TAG" ] || refuse "$DOCKERFILE header names no ds41f-<short> build tag"

  local f
  for f in "${RECIPE_FILES[@]}"; do
    grep -q "^container: $TAG_BASE@sha256:[0-9a-f]\{64\}$" "$RECIPES/$f" \
      || refuse "$f: container: is not '$TAG_BASE@sha256:<64 hex>'"
    digests+=("$(sed -n "s|^container: $TAG_BASE@sha256:\([0-9a-f]\{64\}\)$|\1|p" "$RECIPES/$f")")
  done
  unique=$(printf '%s\n' "${digests[@]}" | sort -u)
  [ "$(printf '%s\n' "$unique" | wc -l)" -eq 1 ] \
    || refuse "the recipe digests disagree: $(printf '%s ' "${digests[@]}")"
  D_OLD=$unique
  printf '%s' "$D_OLD" | grep -Eq '^[0-9a-f]{64}$' || refuse "digest is not 64 hex: $D_OLD"
  grep -q "$TAG_BASE@sha256:${D_OLD:0:8}…" "$README" \
    || refuse "$README: the image row does not carry sha256:${D_OLD:0:8}… "
}

# --------------------------------------------------------------------------
# Step 1: preflight.
# --------------------------------------------------------------------------
preflight() {
  local dirty arch rootdir df_out free_gb block=1
  # One run at a time; the kernel releases the lock with the process (no stale
  # lock file to clean up, and nothing in the repo).
  exec 9>"$LOCK"
  flock -n 9 || refuse "another upgrade-picom run holds $LOCK"
  command -v docker >/dev/null || refuse "docker is not on PATH"
  command -v ssh >/dev/null || refuse "ssh is not on PATH"
  command -v gh >/dev/null || refuse "gh is not on PATH"
  command -v curl >/dev/null || refuse "curl is not on PATH"
  command -v python3 >/dev/null || refuse "python3 is not on PATH"

  dirty=$(git -C "$REPO_ROOT" status --porcelain -- recipes/ds4) \
    || refuse "cannot read git status for the checkout"
  [ -z "$dirty" ] \
    || refuse "recipes/ds4 is not clean to HEAD (the fingerprint must be recomputable from the commit):"$'\n'"$dirty"

  gh auth status >/dev/null 2>&1 || refuse "gh is not authenticated (gh auth status failed)"

  grep -q '^ARG BUILD_SHA' "$RECIPES/$DOCKERFILE" || block=0
  # shellcheck disable=SC2016  # Dockerfile text, not a shell expansion
  grep -q 'littlecedar.build-sha="${BUILD_SHA}"' "$RECIPES/$DOCKERFILE" || block=0
  grep -q '/opt/picom/build-sha' "$RECIPES/$DOCKERFILE" || block=0
  [ "$block" = 1 ] \
    || refuse "$DOCKERFILE carries no build-fingerprint block (ARG BUILD_SHA, the label, /opt/picom/build-sha): its image cannot be identified by fingerprint"

  if [ -n "$HOST" ]; then
    ssh -o BatchMode=yes -o ConnectTimeout=10 "$HOST" 'docker version --format "{{.Server.Version}}"' \
      >/dev/null || refuse "host $HOST does not answer 'docker version'"
    arch=$(ssh -o BatchMode=yes -o ConnectTimeout=10 "$HOST" 'uname -m') \
      || refuse "cannot read uname -m on $HOST"
    [ "$arch" = aarch64 ] \
      || refuse "host $HOST is $arch, not aarch64: the engine compiles sm_121a only"
    rootdir=$(ssh -o BatchMode=yes "$HOST" 'docker info --format "{{.DockerRootDir}}"') \
      || refuse "cannot read the docker root on $HOST"
    df_out=$(ssh -o BatchMode=yes "$HOST" "df -Pk '$rootdir' | tail -n 1") \
      || refuse "cannot read free space on $HOST:$rootdir"
    free_gb=$(printf '%s\n' "$df_out" | awk '{printf "%d", $4 / 1048576}')
    [ "${free_gb:-0}" -ge "$MIN_FREE_GB" ] \
      || refuse "host $HOST has ${free_gb:-?} GB free on $rootdir; the build needs $MIN_FREE_GB GB"
  fi
}

# --------------------------------------------------------------------------
# Step 2: resolve the target commit.
# --------------------------------------------------------------------------
resolve_target() {
  local tag='' commit='' refjson obj_type obj_sha status
  if [ -n "$REF" ]; then
    if printf '%s' "$REF" | grep -Eq '^[0-9a-f]{40}$'; then
      commit=$REF
    elif printf '%s' "$REF" | grep -Eq '^[0-9a-f]{7,39}$'; then
      refuse "--ref is a short sha ($REF); name the full 40-hex commit"
    else
      tag=$REF
    fi
  else
    tag=$(gh api "repos/$UPSTREAM_REPO/releases/latest" --jq .tag_name) \
      || refuse "cannot read the latest release of $UPSTREAM_REPO"
  fi
  if [ -z "$commit" ]; then
    [ -n "$tag" ] || refuse "no release tag resolved and no --ref given"
    refjson=$(gh api "repos/$UPSTREAM_REPO/git/ref/tags/$tag") \
      || refuse "upstream tag $tag not found in $UPSTREAM_REPO"
    obj_type=$(printf '%s' "$refjson" \
      | python3 -c 'import json,sys; print(json.load(sys.stdin)["object"]["type"])')
    obj_sha=$(printf '%s' "$refjson" \
      | python3 -c 'import json,sys; print(json.load(sys.stdin)["object"]["sha"])')
    if [ "$obj_type" = tag ]; then
      commit=$(gh api "repos/$UPSTREAM_REPO/git/tags/$obj_sha" --jq .object.sha) \
        || refuse "cannot dereference annotated tag $tag"
    else
      commit=$obj_sha
    fi
  fi
  printf '%s' "$commit" | grep -Eq '^[0-9a-f]{40}$' || refuse "resolved commit is not 40 hex: $commit"
  status=$(gh api "repos/$UPSTREAM_REPO/compare/$commit...$UPSTREAM_BRANCH" --jq .status) \
    || refuse "commit $commit is not reachable in $UPSTREAM_REPO"
  case "$status" in
    ahead|identical) ;;
    *) refuse "commit $commit is not on $UPSTREAM_BRANCH (compare status: $status)" ;;
  esac
  printf '%s\n' "$commit"
}

# --------------------------------------------------------------------------
# Step 3: classify before any write.
# --------------------------------------------------------------------------
COMMIT=
F=
VERSION=
TAG=
D_OLD=
S_REF=
S_TAG=

main() {
  local labels new_sha desc ver local_tag_labels reg_labels reg_version class GOT_DIGEST version_ok

  preflight
  F=$(fingerprint "$DOCKERFILE")
  VERSION=$(image_version)
  COMMIT=$(resolve_target)
  if [ -n "$VERSION" ]; then
    TAG="$TAG_BASE:$VERSION"
  else
    TAG="$TAG_BASE:ds41f-${COMMIT:0:7}"
  fi
  read_sites
  CLASS_REF=$S_REF
  CLASS_TAG=$S_TAG
  CLASS_DIGEST=$D_OLD

  note "image $IMAGE ($PKG), target $COMMIT, fingerprint $F${VERSION:+, version $VERSION}"
  note "sites: Dockerfile refs=${S_REF:0:7} tag=ds41f-$S_TAG, digest sha256:${D_OLD:0:8}…"

  # already at target: refs equal, the pinned digest is anonymous-pullable and
  # its fingerprint, commit and (when the image is versioned) version labels are
  # ours. A version bump alone must classify as build: the tag names the version.
  labels=$(ghcr labels "$TAG_BASE@sha256:$D_OLD" 2>/dev/null || true)
  version_ok=1
  if [ -n "$VERSION" ]; then
    ver=$(printf '%s\n' "$labels" | sed -n 4p)
    [ "$ver" = "$VERSION" ] || version_ok=0
  fi
  if [ "$S_REF" = "$COMMIT" ] && [ "$S_TAG" = "${COMMIT:0:7}" ] \
     && [ -n "$labels" ] && [ "$version_ok" = 1 ]; then
    new_sha=$(printf '%s\n' "$labels" | sed -n 1p)
    desc=$(printf '%s\n' "$labels" | sed -n 2p)
    if [ "$new_sha" = "$F" ] && [ "${desc##*@}" = "$COMMIT" ]; then
      note "already at target: pin $S_REF, digest sha256:${D_OLD:0:8}… carries label $F${VERSION:+, version $VERSION} and @$COMMIT"
      exit 0
    fi
  fi

  # resume: the fixed tag already carries this fingerprint, commit and (when
  # versioned) version, either on the build host (skip the build) or in the
  # registry (skip build and push). A tag whose labels do not match is rebuilt.
  class=build
  if [ -n "$HOST" ]; then
    local_tag_labels=$(ssh -o BatchMode=yes "$HOST" \
      "docker image inspect --format '{{index .Config.Labels \"littlecedar.build-sha\"}}|{{index .Config.Labels \"org.opencontainers.image.description\"}}|{{index .Config.Labels \"org.opencontainers.image.version\"}}' $TAG" \
      2>/dev/null || true)
    if [ "$(printf '%s' "$local_tag_labels" | cut -d'|' -f1)" = "$F" ] \
       && [ "$(printf '%s' "$local_tag_labels" | cut -d'|' -f2)" != "" ] \
       && [ "$(printf '%s' "$local_tag_labels" | cut -d'|' -f2 | sed 's/.*@//')" = "$COMMIT" ] \
       && { [ -z "$VERSION" ] || [ "$(printf '%s' "$local_tag_labels" | cut -d'|' -f3)" = "$VERSION" ]; }; then
      class=resume-local
    fi
  fi
  reg_labels=$(ghcr labels "$TAG" 2>/dev/null || true)
  reg_version=$(printf '%s\n' "$reg_labels" | sed -n 4p)
  if [ "$(printf '%s\n' "$reg_labels" | sed -n 1p)" = "$F" ] \
     && [ "$(printf '%s\n' "$reg_labels" | sed -n 2p)" != "" ] \
     && [ "$(printf '%s\n' "$reg_labels" | sed -n 2p | sed 's/.*@//')" = "$COMMIT" ] \
     && { [ -z "$VERSION" ] || [ "$reg_version" = "$VERSION" ]; }; then
    class=resume-registry
  fi

  if [ "$DRY_RUN" -eq 1 ]; then
    note "dry-run: classification $class (tag $TAG)"
    [ "$class" = build ] || exit 0
    note "dry-run: would build${HOST:+ on $HOST}, probe, push, gate, then pin 5 sites and run tests"
    exit 0
  fi

  [ -n "$HOST" ] || refuse "--host is required for a build (only --dry-run may omit it)"

  if [ "$class" = build ]; then
    build_image
    probe_image
    push_and_gate
  elif [ "$class" = resume-local ]; then
    note "resume: $TAG on $HOST already carries $F and @$COMMIT; skipping the build"
    probe_image
    push_and_gate
  else
    note "resume: registry tag $TAG already carries $F and @$COMMIT; skipping build and push"
    GOT_DIGEST=$(ghcr digest "$TAG")
    [ -n "$GOT_DIGEST" ] || fail_gate "registry tag $TAG answers no digest"
  fi

  pin_sites "$GOT_DIGEST"
  note "target $COMMIT"
  note "fingerprint $F"
  note "tag $TAG"
  note "digest $GOT_DIGEST"
  note "sites: 2 Dockerfile refs + header tag, ${#RECIPE_FILES[@]} recipe digests, README prefix"
  note "elapsed $(( $(date +%s) - STARTED ))s"
}

# --------------------------------------------------------------------------
# Step 4: build natively on the host.
# --------------------------------------------------------------------------
TMP=
cleanup() { [ -n "$TMP" ] && ssh -o BatchMode=yes "$HOST" "rm -rf '$TMP'" >/dev/null 2>&1 || true; }
trap cleanup EXIT

build_image() {
  local version_arg=''
  if [ -n "$VERSION" ]; then version_arg="--build-arg ANEDA_VERSION='$VERSION'"; fi
  TMP=$(ssh -o BatchMode=yes "$HOST" 'mktemp -d /tmp/upgrade-picom.XXXXXX') \
    || fail_build "cannot create a build directory on $HOST"
  [ -n "$TMP" ] || fail_build "the build directory came back empty"
  tar -C "$RECIPES" -cf - . | ssh -o BatchMode=yes "$HOST" "tar -C '$TMP' -xf -" \
    || fail_build "cannot copy the build context to $HOST"
  note "building $TAG on $HOST (context $TMP)"
  ssh -o BatchMode=yes "$HOST" \
    "cd '$TMP' && docker build --platform linux/arm64 --build-arg BUILD_SHA='$F' --build-arg '$REF_VAR=$COMMIT'${version_arg:+ $version_arg} -f '$DOCKERFILE' -t '$TAG' ." \
    || fail_build "docker build failed on $HOST"
}

# --------------------------------------------------------------------------
# Step 5: static probes (no GPU).
# --------------------------------------------------------------------------
probe_image() {
  local version_env=''
  if [ -n "$VERSION" ]; then version_env="-e ANEDA_VERSION='$VERSION'"; fi
  ssh -o BatchMode=yes "$HOST" "docker run --rm -i -e BUILD_SHA='$F' -e IMAGE='$IMAGE'${version_env:+ $version_env} '$TAG' sh -s" <<'PROBE' \
    || fail_build "static probes failed in $TAG"
set -eu
for b in dsgb10_rank dsfront dsw_convert dsw_verify dsw_load engram_pack; do
  test -x "/opt/picom/bin/$b"
  test "$(od -An -tx1 -j18 -N2 "/opt/picom/bin/$b" | tr -d ' \n')" = b700
  ! ldd "/opt/picom/bin/$b" | grep -q "not found"
done
grep -aq DSGB10_REUSE_EXACT /opt/picom/bin/dsgb10_rank
for f in --prediction --stream-tool-args; do
  grep -aq -- "$f" /opt/picom/bin/dsfront
done
if [ "$IMAGE" = aneda ]; then
  grep -aq WEIGHTLESS_STEER_PATH /opt/picom/bin/dsgb10_rank
  grep -aq -- "the engine cannot steer" /opt/picom/bin/dsfront
else
  # Picom must not carry steering: it is the Aneda arm's capability.
  ! grep -aq WEIGHTLESS_STEER_PATH /opt/picom/bin/dsgb10_rank
  ! grep -aq -- "the engine cannot steer" /opt/picom/bin/dsfront
fi
test "$(cat /opt/picom/build-sha)" = "$BUILD_SHA"
if [ -n "${ANEDA_VERSION:-}" ]; then
  test "$(cat /opt/picom/aneda-version)" = "$ANEDA_VERSION"
fi
echo probes-ok
PROBE

  local labels
  labels=$(ssh -o BatchMode=yes "$HOST" \
    "docker image inspect --format '{{json .Config.Labels}}' '$TAG'") \
    || fail_build "cannot read the labels of $TAG on $HOST"
  printf '%s' "$labels" | python3 -c '
import json, sys
want_sha, want_commit, want_version = sys.argv[1], sys.argv[2], sys.argv[3]
labels = json.load(sys.stdin)
sha = labels.get("littlecedar.build-sha", "")
desc = labels.get("org.opencontainers.image.description", "")
lic = labels.get("org.opencontainers.image.licenses", "")
ver = labels.get("org.opencontainers.image.version", "")
if sha != want_sha:
    sys.exit(f"build-sha label {sha!r} != {want_sha!r}")
if not desc.endswith("@" + want_commit):
    sys.exit(f"description {desc!r} does not end @{want_commit}")
if lic != "MIT":
    sys.exit(f"license label {lic!r} != MIT")
if want_version and ver != want_version:
    sys.exit(f"version label {ver!r} != {want_version!r}")
' "$F" "$COMMIT" "$VERSION" || fail_build "label gate failed for $TAG"
  note "static probes passed: aarch64 ELF, ldd resolved, $IMAGE flags, build-sha $F${VERSION:+, version $VERSION}"
}

# --------------------------------------------------------------------------
# Step 6: push and the anonymous gate.
# --------------------------------------------------------------------------
push_and_gate() {
  local out digest code cfg
  out=$(ssh -o BatchMode=yes "$HOST" "docker push '$TAG'") \
    || fail_gate "docker push $TAG failed on $HOST"
  digest=$(printf '%s\n' "$out" | sed -n 's/^digest: \(sha256:[0-9a-f]\{64\}\)$/\1/p' | tail -n 1)
  if [ -z "$digest" ]; then
    digest=$(ssh -o BatchMode=yes "$HOST" "docker manifest inspect -v '$TAG'" \
      | python3 -c '
import json, sys

def find(obj, seen=None):
    if isinstance(obj, dict):
        desc = obj.get("Descriptor")
        if isinstance(desc, dict) and desc.get("digest"):
            platform = desc.get("platform") or {}
            if platform.get("architecture") == "arm64":
                return desc["digest"]
    for value in obj.values() if isinstance(obj, dict) else obj:
        found = find(value)
        if found:
            return found
    return ""

print(find(json.load(sys.stdin)))
')
  fi
  printf '%s' "$digest" | grep -Eq '^sha256:[0-9a-f]{64}$' || fail_gate "no digest for $TAG (push and manifest inspect)"
  note "pushed $TAG as $digest"
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 60 \
    "https://ghcr.io/token?scope=repository:littlecedar/$PKG:pull")
  [ "$code" = 200 ] \
    || fail_gate "the anonymous pull-token call answered $code: the package is not public"
  cfg=$(mktemp -d)
  DOCKER_CONFIG="$cfg" docker manifest inspect "$TAG_BASE@$digest" >/dev/null \
    || { rmdir "$cfg" 2>/dev/null; fail_gate "anonymous manifest inspect failed for $TAG_BASE@$digest"; }
  rmdir "$cfg" 2>/dev/null || true
  note "anonymous gate passed: pull token 200, manifest resolves"
  # Set the caller's variable: notes on stdout would otherwise be captured by
  # `GOT_DIGEST=$(push_and_gate)` and pinned as part of the digest.
  GOT_DIGEST=$digest
}

# --------------------------------------------------------------------------
# Step 7: re-read, then write the pin manifest.
# --------------------------------------------------------------------------
write_sites() {
  # Each argument is one `path<TAB>old<TAB>new<TAB>count` job. Every replacement
  # is computed in memory against the pre-read text and staged beside its target;
  # only when every site is staged are the staged files renamed into place. A
  # failure before the rename phase leaves every target exactly as it was.
  #
  # shortcut: a process killed between two renames leaves a mix; the fixed tag
  # still holds the digest and a re-run reclassifies and repairs it.
  python3 - "$@" <<'PY'
import os
import sys
import tempfile

# Test hook: the path at which staging is made to fail, so the all-or-nothing
# guarantee can be exercised against the real sites (tests/test_upgrade_picom.py).
fail_at = os.environ.get("UPGRADE_PICOM_STAGE_FAIL", "")

files = {}
for line in sys.argv[1:]:
    path, old, new, count = line.split("\t")
    files.setdefault(path, []).append((old, new, int(count)))

staged = []
try:
    for path, edits in files.items():
        if fail_at and os.path.abspath(path) == fail_at:
            raise OSError(f"{path}: simulated write failure (UPGRADE_PICOM_STAGE_FAIL)")
        with open(path, encoding="utf-8") as fh:
            original = fh.read()
        for old, new, want in edits:
            got = original.count(old)
            if got != want:
                raise OSError(f"{path}: expected {want} of {old!r}, found {got}")
        text = original
        for old, new, want in edits:
            text = text.replace(old, new)
        directory = os.path.dirname(os.path.abspath(path))
        fd, tmp = tempfile.mkstemp(prefix=".upgrade-picom.", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, os.stat(path).st_mode & 0o7777)
        except BaseException:
            os.unlink(tmp)
            raise
        staged.append((tmp, path))
except BaseException as exc:
    for tmp, _ in staged:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if isinstance(exc, OSError):
        print(f"upgrade-picom: {exc}", file=sys.stderr)
        raise SystemExit(1)
    raise
for tmp, path in staged:
    os.replace(tmp, path)
PY
}

pin_sites() {
  local digest=$1 hex=${1#sha256:} new_short=${COMMIT:0:7} f prose
  # Re-read every site; one that moved since classification aborts with nothing
  # written (a peer session may have re-pinned while this one built).
  read_sites
  [ "$D_OLD" = "$CLASS_DIGEST" ] \
    || refuse "the pinned digest changed since classification: $CLASS_DIGEST -> $D_OLD; nothing written"
  [ "$S_REF" = "$CLASS_REF" ] \
    || refuse "the Dockerfile ref changed since classification: $CLASS_REF -> $S_REF; nothing written"
  [ "$S_TAG" = "$CLASS_TAG" ] \
    || refuse "the Dockerfile header tag changed since classification: $CLASS_TAG -> $S_TAG; nothing written"

  local -a jobs=()
  jobs+=("$RECIPES/$DOCKERFILE"$'\t'"ARG $REF_VAR=$CLASS_REF"$'\t'"ARG $REF_VAR=$COMMIT"$'\t'"2")
  jobs+=("$RECIPES/$DOCKERFILE"$'\t'"ds41f-$CLASS_TAG"$'\t'"ds41f-$new_short"$'\t'"1")
  for f in "${RECIPE_FILES[@]}"; do
    jobs+=("$RECIPES/$f"$'\t'"@sha256:$CLASS_DIGEST"$'\t'"@$digest"$'\t'"1")
  done
  jobs+=("$README"$'\t'"@sha256:${CLASS_DIGEST:0:8}…"$'\t'"@sha256:${hex:0:8}…"$'\t'"1")
  write_sites "${jobs[@]}" \
    || refuse "the pin write failed before any rename: the tree still holds the old sites"
  note "pinned: $DOCKERFILE (2 refs + header tag), ${#RECIPE_FILES[@]} recipe digests, $README prefix"

  note "prose sites still naming the old digest (not rewritten):"
  prose=$(grep -rIl "sha256:${CLASS_DIGEST:0:8}" "$RECIPES" 2>/dev/null \
    | grep -v -E "/(${DOCKERFILE}|$(IFS='|'; printf '%s' "${RECIPE_FILES[*]}")|README\.md)$" \
    || true)
  printf '%s\n' "${prose:-  (none)}"

  ( cd "$REPO_ROOT" && uv run python -B -m unittest tests.test_ds4_recipes -q ) \
    || fail_build "the pin landed but tests.test_ds4_recipes is red"
}

main "$@"

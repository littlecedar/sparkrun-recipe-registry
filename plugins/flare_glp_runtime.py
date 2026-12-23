"""Sparkrun runtime ``flare-glp``: Flare with the GLP model-alias proxy.

Derived from the shipped ``sparkrun-flare`` runtime/executor. The plain Flare
serving contract is kept flag-for-flag; setting ``steered_model_name`` adds the
rank-0 ``flare-glp-proxy`` sidecar as explicit structured config instead of a
recipe ``command:`` shell wrapper.

The container mounts the existing ``runtime-cache/vllm/<model_key>`` leaf as
``/cache/runtime``. With ``flare_glp.source`` the plugin resolves the core
directly under the configured HF cache: it materializes a hardlinked
real-directory tree at
``<HF_HUB_CACHE>/models--<repo>/flare-glp-materialized/<revision>/`` (no
symlinks inside, no bulk copy), and Flare serves
``.../model.safetensors`` from that tree. ``/cache/runtime/flare`` holds only
local trust files, logs, the optional API key, and prefix-cache state. Without
a source, an explicit ``package_path`` keeps the historical direct-package
behavior. ``get_family`` therefore keeps the historical ``vllm`` family:
changing it would move the runtime cache leaf and the model-distribution format
for this arm without changing serving.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import re
import shlex
import socket
import sys
from pathlib import Path, PurePosixPath

from sparkrun.orchestration.executors.docker import DockerExecutor
from sparkrun.plugins import RuntimePlugin

SPARKRUN_PLUGIN_API_VERSION = 1

_DEFAULT_NO_LOG_PATH = ("/metrics", "/health", "/v1/models")

# Serving options follow NVIDIA/hyperflare-inference v0.7.9 (1eb3ad45), flare-cli/src/cli.rs.
_FLAGS = {
    "deployment": "--deployment",
    "tensor_parallel": "--tensor-parallel",
    "host": "--host",
    "port": "--port",
    "served_model_name": "--served-model-name",
    "max_num_seqs": "--max-concurrency",
    "memory_limit": "--memory-limit",
    "kv_cache_limit": "--kv-cache-limit",
    "api_key_file": "--api-key-file",
    "trust_store": "--trust-store",
    "scheduler_policy": "--scheduler-policy",
    "mtp_draft_tokens": "--mtp-draft-tokens",
    "mtp_adaptive_verification": "--mtp-adaptive-verification",
    "no_mtp_adaptive_verification": "--no-mtp-adaptive-verification",
    "prefix_cache_memory": "--prefix-cache-memory",
    "prefix_cache_disk": "--prefix-cache-disk",
    "prefix_cache_disk_limit": "--prefix-cache-disk-limit",
    "embedding_table_storage": "--embedding-table-storage",
    "embedding_table_cache_size": "--embedding-table-cache-size",
    "embedding_table_resident_scales": "--embedding-table-resident-scales",
    "verify_weights": "--verify-weights",
    "publisher_keys": "--publisher-keys",
    "dangerously_approve_key": "--dangerously-approve-key",
    "dangerously_accept_publisher": "--dangerously-accept-publisher",
    "pool_vram_memory": "--pool-vram-memory",
    "pool_ram_memory": "--pool-ram-memory",
    "roce_switch_only": "--roce-switch-only",
    "no_advertise": "--no-advertise",
    "bypass_performance_check": "--bypass-performance-check",
    "scheduler_terminal_value": "--scheduler-terminal-value",
    "scheduler_terminal_age_price": "--scheduler-terminal-age-price",
    "scheduler_checkpoint_extra_work_fraction": "--scheduler-checkpoint-extra-work-fraction",
    "no_embedding_table_resident_scales": "--no-embedding-table-resident-scales",
    "no_embedding_table_prefetch": "--no-embedding-table-prefetch",
    "embedding_table_workers": "--embedding-table-workers",
    "mtp_verification_token_budget": "--mtp-verification-token-budget",
    "mtp_max_verification_token_budget": "--mtp-max-verification-token-budget",
    "mtp_adaptive_verification_alpha": "--mtp-adaptive-verification-alpha",
    "lossless_kv_compression": "--lossless-kv-compression",
    "prefix_cache_drain_on_shutdown": "--prefix-cache-drain-on-shutdown",
    "prefix_cache_max_age": "--prefix-cache-max-age",
    "prefix_cache_pool": "--prefix-cache-pool",
    "prefix_cache_pool_ca": "--prefix-cache-pool-ca",
    "offline": "--offline",
    "prestaged": "--prestaged",
    "core_cache": "--core-cache",
}
_DEFAULT_CORE_CACHE = "/cache/runtime/flare/cores"
_BOOLS = frozenset(
    {
        "verify_weights",
        "mtp_adaptive_verification",
        "no_mtp_adaptive_verification",
        "embedding_table_resident_scales",
        "no_embedding_table_resident_scales",
        "no_embedding_table_prefetch",
        "roce_switch_only",
        "no_advertise",
        "bypass_performance_check",
        "offline",
        "prestaged",
    }
)
_POSITIVE_INTS = {"tensor_parallel", "max_num_seqs", "mtp_verification_token_budget", "mtp_max_verification_token_budget", "embedding_table_workers"}
_FLOATS = {
    "scheduler_terminal_value",
    "scheduler_terminal_age_price",
    "scheduler_checkpoint_extra_work_fraction",
    "mtp_adaptive_verification_alpha",
}
_SIZES = {
    "memory_limit",
    "pool_vram_memory",
    "pool_ram_memory",
    "prefix_cache_memory",
    "prefix_cache_disk_limit",
    "embedding_table_cache_size",
}
_EQUAL_FLAGS = {"memory_limit", "pool_vram_memory", "pool_ram_memory", "prefix_cache_drain_on_shutdown"}
_HEAD_ONLY = {"host", "port", "served_model_name", "api_key_file", "no_advertise", "scheduler_policy", "bypass_performance_check"} | (
    _FLOATS - {"mtp_adaptive_verification_alpha"}
)
_PARALLELISM = ("tensor_parallel", "pipeline_parallel", "data_parallel", "expert_parallel", "context_parallel", "ep_size")
_UNSUPPORTED = {
    "prefix_cache_disk_transport": "upstream removed this option; omit it to use native disk cache transport",
    "kv_cache_dtype": "cache precision comes from the prepared package",
    "dtype": "weight precision comes from the prepared package",
    "api_key": "use api_key_file with a mounted key file",
    "rank": "rank is assigned by the native launcher",
    "rendezvous": "rendezvous is assigned by the native launcher",
    "gpus": "this adapter uses visible GPU 0; select the host GPU through the executor",
    "max_concurrency": "use the portable max_num_seqs setting",
}
_CHOICES = {
    "scheduler_policy": {"balanced", "throughput"},
    "embedding_table_storage": {"disk", "ram"},
    "lossless_kv_compression": {"cpu", "gpu", "off"},
    "embedding_table_workers": {1, 2, 4, 8},
}
_APIS = ("chat_completions", "responses", "messages")
_GLP_KEYS = (
    "steered_model_name",
    "steered_alpha",
    "steering_param",
    "allow_alpha_override",
    "max_body_bytes",
    "proxy_startup_timeout",
    "internal_host",
    "internal_port",
    "request_log",
    "no_log_path",
)
_PUBLISHED_SOURCE_KEYS = (
    "repository",
    "revision",
    "publisher_namespace",
    "publisher_public_key",
    "publisher_name",
)
_REPOSITORY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
_SHA40_RE = re.compile(r"[0-9a-f]{40}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_NAMESPACE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def _validate_published_source(value):
    if not isinstance(value, dict):
        raise ValueError("flare_glp.source must be a mapping")
    unknown = sorted(set(value) - set(_PUBLISHED_SOURCE_KEYS))
    if unknown:
        raise ValueError("unknown flare_glp.source settings: " + ", ".join(unknown))
    missing = [key for key in _PUBLISHED_SOURCE_KEYS if key not in value]
    if missing:
        raise ValueError("flare_glp.source requires " + ", ".join(missing))
    repository = _text(value["repository"], "flare_glp.source.repository").strip()
    if not _REPOSITORY_RE.fullmatch(repository):
        raise ValueError("flare_glp.source.repository must be a Hugging Face ORG/REPO id")
    revision = _text(value["revision"], "flare_glp.source.revision").strip()
    if not _SHA40_RE.fullmatch(revision):
        raise ValueError("flare_glp.source.revision must be a full lowercase 40-hex commit SHA")
    namespace = _text(value["publisher_namespace"], "flare_glp.source.publisher_namespace").strip()
    if not _NAMESPACE_RE.fullmatch(namespace):
        raise ValueError("flare_glp.source.publisher_namespace must be a publisher namespace name")
    public_key = _text(value["publisher_public_key"], "flare_glp.source.publisher_public_key").strip()
    if not _SHA256_RE.fullmatch(public_key):
        raise ValueError("flare_glp.source.publisher_public_key must be 32 bytes of lowercase hex")
    name = _text(value["publisher_name"], "flare_glp.source.publisher_name").strip()
    return {
        "repository": repository,
        "revision": revision,
        "publisher_namespace": namespace,
        "publisher_public_key": public_key,
        "publisher_name": name,
    }


def parse_flare_glp_item(value, recipe):
    if getattr(recipe, "runtime", None) != "flare-glp":
        raise ValueError("flare_glp is only supported by runtime: flare-glp")
    if not isinstance(value, dict):
        raise ValueError("flare_glp must be a mapping")
    unknown = sorted(set(value) - {"source"})
    if unknown:
        raise ValueError("unknown flare_glp settings: " + ", ".join(unknown))
    if "source" not in value:
        raise ValueError("flare_glp requires source")
    return {"source": _validate_published_source(value["source"])}


def validate_flare_glp_item(value, recipe):
    try:
        parse_flare_glp_item(value, recipe)
    except (TypeError, ValueError) as exc:
        return [str(exc)]
    return []


def export_flare_glp_item(value, recipe):
    if isinstance(value, dict) and isinstance(value.get("source"), dict):
        return {"source": {key: value["source"][key] for key in _PUBLISHED_SOURCE_KEYS}}
    return value


def register(v):
    from sparkrun.plugins import FunctionalRecipeItemHandler, register_recipe_item

    register_recipe_item(
        "flare_glp",
        FunctionalRecipeItemHandler(
            parse_item=parse_flare_glp_item,
            validate_item=validate_flare_glp_item,
            export_item=export_flare_glp_item,
        ),
        owner="sparkrun-recipe-registry-plugins",
    )


def _published_source(recipe):
    item = None
    getter = getattr(recipe, "plugin_item", None)
    if callable(getter):
        item = getter("flare_glp")
    if item is None and isinstance(getattr(recipe, "plugin_items", None), dict):
        item = recipe.plugin_items.get("flare_glp")
    if item is None:
        runtime_config = getattr(recipe, "runtime_config", None)
        if isinstance(runtime_config, dict):
            item = runtime_config.get("flare_glp")
    if item is None:
        return None
    if not isinstance(item, dict):
        raise ValueError("flare_glp must be a mapping")
    if "source" not in item:
        raise ValueError("flare_glp requires source")
    return _validate_published_source(item["source"])


_PUBLISHED_STAGE_SCRIPT = r'''
set -euo pipefail
source_repo="$1"
source_revision="$2"
package="$3"
trust_store="$4"
publisher_keys="$5"
publisher_json="$6"
trust_toml="$7"
rank="$8"

for tool in cp dirname find mkdir mktemp mv readlink rm stat chmod; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    printf '[flare-glp] required utility missing: %s\n' "$tool" >&2
    exit 2
  fi
done

if [[ -n "${HF_HUB_CACHE:-}" ]]; then
  hub_cache="${HF_HUB_CACHE%/}"
elif [[ -n "${HF_HOME:-}" ]]; then
  hub_cache="${HF_HOME%/}/hub"
elif [[ -n "${HOME:-}" ]]; then
  hub_cache="${HOME%/}/.cache/huggingface/hub"
else
  hub_cache="/cache/huggingface/hub"
fi
case "$hub_cache" in
  /*) ;;
  *) hub_cache="$PWD/${hub_cache#./}" ;;
esac
repo_dir="models--${source_repo//\//--}"
snapshot="${hub_cache}/${repo_dir}/snapshots/${source_revision}"
if [[ ! -d "$snapshot" ]]; then
  printf '[flare-glp] published core snapshot missing: %s (pre-stage %s at revision %s in the configured HF cache; the repository may be gated)\n' "$snapshot" "$source_repo" "$source_revision" >&2
  exit 2
fi
if ! resolved_hub="$(readlink -f -- "$hub_cache")"; then
  printf '[flare-glp] cannot resolve configured HF cache path: %s\n' "$hub_cache" >&2
  exit 2
fi
hub_cache="$resolved_hub"
snapshot="${hub_cache}/${repo_dir}/snapshots/${source_revision}"
for entry in model.safetensors weights deployments; do
  if [[ ! -e "$snapshot/$entry" ]]; then
    printf '[flare-glp] published core snapshot incomplete: missing %s\n' "$snapshot/$entry" >&2
    exit 2
  fi
done

materialized="${hub_cache}/${repo_dir}/flare-glp-materialized/${source_revision}"
if [[ "$package" != "${materialized}/model.safetensors" ]]; then
  printf '[flare-glp] package path does not match configured HF cache materialized core: expected %s, got %s\n' "${materialized}/model.safetensors" "$package" >&2
  exit 2
fi

materialized_ready() {
  local root="$1" bad
  [[ -d "$root" && ! -L "$root" ]] || return 1
  [[ -f "$root/model.safetensors" && ! -L "$root/model.safetensors" ]] || return 1
  [[ -d "$root/weights" && ! -L "$root/weights" ]] || return 1
  [[ -d "$root/deployments" && ! -L "$root/deployments" ]] || return 1
  if ! bad="$(find "$root" ! -type d ! -type f -print -quit 2>/dev/null)"; then
    return 1
  fi
  [[ -z "$bad" ]]
}

work_dir=""
cleanup() {
  if [[ -n "${work_dir:-}" && ( -e "$work_dir" || -L "$work_dir" ) ]]; then rm -rf -- "$work_dir"; fi
}
trap cleanup EXIT

if ! materialized_ready "$materialized"; then
  if [[ -e "$materialized" || -L "$materialized" ]]; then
    printf '[flare-glp] existing materialized core tree is invalid: %s (move or remove it to rebuild)\n' "$materialized" >&2
    exit 2
  fi
  materialized_parent="$(dirname "$materialized")"
  if ! mkdir -p -- "$materialized_parent"; then
    printf '[flare-glp] cannot create materialized core parent: %s\n' "$materialized_parent" >&2
    exit 2
  fi
  if ! work_dir="$(mktemp -d "${materialized_parent}/.tmp.XXXXXX")"; then
    printf '[flare-glp] cannot create materialized core work directory under %s\n' "$materialized_parent" >&2
    exit 2
  fi
  for entry in model.safetensors weights deployments; do
    if ! cp -RLl -- "$snapshot/$entry" "$work_dir/$entry"; then
      printf '[flare-glp] failed to hardlink published core entry %s into %s (the configured HF cache must be writable and support hardlinks on one filesystem; snapshot/blobs and materialized tree must share a filesystem and ownership must permit hardlinks)\n' "$snapshot/$entry" "$work_dir" >&2
      exit 2
    fi
  done
  if ! materialized_ready "$work_dir"; then
    printf '[flare-glp] materialized core tree validation failed at %s (expected real regular files and directories with no symlinks)\n' "$work_dir" >&2
    exit 2
  fi
  if mv -T -- "$work_dir" "$materialized" 2>/dev/null; then
    work_dir=""
  elif materialized_ready "$materialized"; then
    :
  else
    printf '[flare-glp] failed to publish materialized core tree at %s\n' "$materialized" >&2
    exit 2
  fi
fi

trust_dir="$(dirname "$trust_store")"
pub_dir="$(dirname "$publisher_keys")"
if ! mkdir -p -- "$trust_dir" "$pub_dir"; then
  printf '[flare-glp] cannot create local trust directory under %s\n' "$trust_dir" >&2
  exit 2
fi
printf '%s' "$publisher_json" > "$publisher_keys"
printf '%s' "$trust_toml" > "$trust_store"
chmod 644 "$publisher_keys" "$trust_store"
if ! flare inspect "$package" --core-cache /tmp/flare-inspect-cores --rank "$rank" --trust-store "$trust_store" --publisher-keys "$publisher_keys" --json >/dev/null; then
  printf '[flare-glp] published core signature/trust verification failed for rank %s\n' "$rank" >&2
  exit 2
fi
owner="$(stat -c '%u:%g' /cache/runtime 2>/dev/null || true)"
if [[ -n "$owner" ]]; then
  chown "$owner" "$publisher_keys" "$trust_store" 2>/dev/null || true
fi
'''


def published_source_stage_argv(source, package, trust_store, publisher_keys, rank):
    key_bytes = bytes.fromhex(source["publisher_public_key"])
    publisher_json = json.dumps(
        [
            {
                "development": False,
                "name": source["publisher_name"],
                "namespace": source["publisher_namespace"],
                "public_key": list(key_bytes),
            }
        ],
        sort_keys=True,
    ) + "\n"
    fingerprint = hashlib.sha256(key_bytes).hexdigest()
    trust_toml = (
        "[[trusted]]\n"
        f'fingerprint = "{fingerprint}"\n'
        f'namespace = {json.dumps(source["publisher_namespace"])}\n'
        f'public_key = "{source["publisher_public_key"]}"\n'
        f'name = {json.dumps(source["publisher_name"])}\n'
        'identity = "profile"\n'
    )
    return [
        "bash",
        "-c",
        _PUBLISHED_STAGE_SCRIPT,
        "flare-glp-published-source",
        source["repository"],
        source["revision"],
        package,
        trust_store,
        publisher_keys,
        publisher_json,
        trust_toml,
        str(rank),
    ]

_SUPERVISOR_SCRIPT = r'''
set -euo pipefail
role="${1:?missing role}"
flare_count="${2:?missing flare argument count}"
shift 2
flare_cmd=("${@:1:flare_count}")
shift "$flare_count"
proxy_cmd=("$@")
log() { printf '[flare-glp] %s\n' "$*" >&2; }

if [[ "$role" == "worker" ]]; then
  command -v "${flare_cmd[0]}" >/dev/null 2>&1 || { log "missing ${flare_cmd[0]}"; exit 127; }
  "${flare_cmd[@]}" &
  fpid=$!
  stopped=0
  cleanup() {
    stopped=1
    kill -TERM "$fpid" 2>/dev/null || true
    wait "$fpid" 2>/dev/null || true
  }
  trap 'cleanup; exit 0' TERM INT
  set +e
  wait "$fpid"
  rc=$?
  set -e
  if [[ "$stopped" == "0" ]]; then log "flare exited rc=${rc}"; fi
  exit "$rc"
fi

[[ "$role" == "head" ]] || { log "invalid role: ${role}"; exit 2; }
if [[ "${#proxy_cmd[@]}" -eq 0 ]]; then log "head role requires proxy command"; exit 2; fi
command -v "${flare_cmd[0]}" >/dev/null 2>&1 || { log "missing ${flare_cmd[0]}"; exit 127; }
command -v "${proxy_cmd[0]}" >/dev/null 2>&1 || { log "missing ${proxy_cmd[0]}"; exit 127; }
"${flare_cmd[@]}" &
fpid=$!
"${proxy_cmd[@]}" &
ppid=$!
stopped=0
cleanup_head() {
  stopped=1
  kill -TERM "$ppid" 2>/dev/null || true
  wait "$ppid" 2>/dev/null || true
  kill -TERM "$fpid" 2>/dev/null || true
  wait "$fpid" 2>/dev/null || true
}
trap 'cleanup_head; exit 0' TERM INT
set +e
wait -n "$fpid" "$ppid"
rc=$?
set -e
if [[ "$stopped" == "0" ]]; then
  log "serve process exited rc=${rc}; draining peer"
  cleanup_head
fi
exit "$rc"
'''


_SHUTDOWN_SCRIPT = r'''
"""Standalone host helper, sent over SSH; depends only on Python's standard library."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time

# The serving process is either `flare` (plain mode) or the bash supervisor
# (GLP mode). A bash supervisor's direct flare child must have installed its
# SIGTERM handler before we signal the supervisor, so a teardown cannot bypass
# Flare's rank drain.
PROBE = r"""
set -eu
file=/tmp/sparkrun_serve.pid
[ -f "$file" ] || exit 0
read -r pid < "$file"
case "$pid" in ''|*[!0-9]*) exit 43;; esac
[ "$pid" -gt 1 ] || exit 43
[ -d "/proc/$pid" ] || exit 0
read -r stat < "/proc/$pid/stat" || exit 43
stat=${stat##*) }
read -r -a fields <<< "$stat"
[ "${fields[0]}" != Z ] || exit 0
read -r started < /tmp/sparkrun_flare.start || exit 43
[ "$started" = "${fields[19]}" ] || exit 43
exe=$(readlink "/proc/$pid/exe") || exit 43
case "$exe" in
    */flare|*/flare\ \(deleted\)) ;;
    */bash)
        fp=""
        for dir in /proc/[0-9]*; do
            [ -d "$dir" ] || continue
            read -r stat < "$dir/stat" 2>/dev/null || continue
            stat=${stat##*) }
            read -r -a cfields <<< "$stat"
            [ "${cfields[1]}" = "$pid" ] || continue
            cexe=$(readlink "$dir/exe" 2>/dev/null || true)
            case "$cexe" in
                */flare|*/flare\ \(deleted\)) fp=${dir##*/} ;;
            esac
        done
        [ -n "$fp" ] || exit 45
        caught=0
        while read -r key value rest; do
            if [ "$key" = SigCgt: ]; then caught=$value; break; fi
        done < "/proc/$fp/status"
        (( (16#$caught & 16384) != 0 )) || exit 45
        ;;
    *) exit 43 ;;
esac
if [ "$1" = signal ]; then
    kill -TERM "$pid" || exit 43
fi
exit 42
"""


def teardown(names, owner, *, remove=True, timeout=20):
    deadline = time.monotonic() + timeout

    def docker(*args, check=True):
        result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=max(0.1, deadline - time.monotonic()))
        if check and result.returncode:
            raise RuntimeError(result.stderr.strip() or "docker operation failed")
        return result

    def census():
        return set(docker("ps", "-aq", "--no-trunc").stdout.split())

    ids = census()
    targets = []
    for name in dict.fromkeys(names):
        result = docker("inspect", name, check=False)
        if result.returncode:
            rows = docker("ps", "-a", "--format", "{{.Names}}").stdout.splitlines()
            if name in rows:
                raise RuntimeError(f"cannot inspect {name}")
            continue
        (item,) = json.loads(result.stdout)
        if item["Id"] not in ids:
            raise RuntimeError(f"container changed during teardown: {name}")
        labels = item["Config"].get("Labels") or {}
        if labels.get("sparkrun.distribution") != owner or labels.get("sparkrun.runtime") != "flare-glp":
            raise RuntimeError(f"refusing teardown of foreign or non-Flare-GLP container: {name}")
        rank = int(labels.get("sparkrun.rank", (re.search(r"_node_(\d+)(?:_flare)?$", name) or [None, "0"])[1]))
        targets.append((rank, item["Id"], name))
    pending = []
    removed = 0
    for rank, identity, name in sorted(targets):
        if identity not in census():
            removed += 1
            continue
        (item,) = json.loads(docker("inspect", identity).stdout)
        if item["State"]["Running"]:
            result = docker("exec", identity, "bash", "-c", PROBE, "flare-glp-shutdown", "signal" if rank == 0 else "wait", check=False)
            if result.returncode not in (0, 42, 45):
                if identity not in census():
                    removed += 1
                    continue
                raise RuntimeError(f"cannot safely identify serving process in {name}; container retained")
            pending.append((identity, name, result.returncode in (42, 45), result.returncode == 45))
        else:
            pending.append((identity, name, False, False))
    while pending:
        remaining = []
        for identity, name, alive, needs_signal in pending:
            if identity not in census():
                removed += 1
                continue
            if alive:
                result = docker("exec", identity, "bash", "-c", PROBE, "flare-glp-shutdown", "signal" if needs_signal else "wait", check=False)
                if result.returncode in (42, 45):
                    remaining.append((identity, name, True, result.returncode == 45))
                    continue
                if result.returncode != 0:
                    if identity not in census():
                        removed += 1
                        continue
                    (item,) = json.loads(docker("inspect", identity).stdout)
                    if item["State"]["Running"]:
                        raise RuntimeError(f"cannot confirm drain of {name}; container retained")
            if remove:
                result = docker("rm", "-f", identity, check=False)
                if result.returncode and identity in census():
                    raise RuntimeError(f"container removal failed: {name}")
            else:
                docker("stop", "--time", "1", identity)
            if remove and identity in census():
                raise RuntimeError(f"container removal failed: {name}")
            removed += 1
        pending = remaining
        if pending:
            if time.monotonic() >= deadline - 0.5:
                raise RuntimeError("Flare GLP drain timed out; containers retained: " + ", ".join(name for _, name, _, _ in pending))
            time.sleep(0.1)
    print(f"sparkrun_removed={removed}")


if __name__ == "__main__":
    try:
        teardown(**json.loads(sys.argv[1]))
    except Exception as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
'''


def _parse_proxy_state(text):
    try:
        import yaml

        loaded = yaml.safe_load(text)
        if isinstance(loaded, dict):
            return loaded
    except Exception:
        pass
    state = {}
    in_process = False
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        stripped = raw.strip()
        if indent == 0:
            key, _, value = stripped.partition(":")
            key = key.strip()
            value = value.strip()
            if key == "process":
                state["process"] = {}
                in_process = True
            else:
                in_process = False
                if value:
                    state[key] = value.strip("'\"")
        elif in_process:
            key, _, value = stripped.partition(":")
            if key.strip():
                state["process"][key.strip()] = value.strip().strip("'\"")
    return state


def _process_alive(pid: int, process=None) -> bool:
    if pid <= 1:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        try:
            fields = stat_path.read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()
            if not fields or fields[0] in {"Z", "X"}:
                return False
            if isinstance(process, dict):
                created = process.get("created")
                if created is not None and str(created) != str(fields[19]):
                    return False
                boot = process.get("boot")
                if boot is not None:
                    try:
                        current_boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
                    except OSError:
                        return False
                    if str(boot) != current_boot:
                        return False
            return True
        except (OSError, IndexError):
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _proxy_state_running(cache_dir, profile_id="sparkrun") -> bool:
    state_path = Path(cache_dir) / "proxy" / "state.yaml"
    try:
        text = state_path.read_text(encoding="utf-8")
    except OSError:
        return False
    state = _parse_proxy_state(text)
    if not isinstance(state, dict):
        return False
    if profile_id is not None and state.get("distribution", "sparkrun") != profile_id:
        return False
    try:
        pid = int(state.get("pid"))
    except (TypeError, ValueError):
        return False
    process = state.get("process")
    if isinstance(process, dict) and process.get("pid") is not None:
        try:
            if int(process["pid"]) != pid:
                return False
        except (TypeError, ValueError):
            return False
    return _process_alive(pid, process if isinstance(process, dict) else None)


def _gateway_supervisor_running() -> bool:
    from sparkrun.plugins import GatewaySupervisor

    return bool(GatewaySupervisor().is_running())


def _resolve_proxy_cache_dir() -> Path:
    try:
        from sparkrun.plugins import resolve_sparkrun_cache_dir
    except ImportError:
        from sparkrun.core.config import resolve_sparkrun_cache_dir
    return Path(resolve_sparkrun_cache_dir())


def _sparkrun_proxy_running() -> bool:
    try:
        return _gateway_supervisor_running()
    except Exception:
        pass
    try:
        try:
            from sparkrun.plugins import get_application_profile
        except ImportError:
            from sparkrun.core.application_profile import get_application_profile

        profile_id = get_application_profile().id
    except Exception:
        profile_id = "sparkrun"
    try:
        return _proxy_state_running(_resolve_proxy_cache_dir(), profile_id)
    except Exception:
        return False


def _normalize_ip(value):
    if not isinstance(value, str):
        return None
    text = value.strip().split("%", 1)[0]
    if not text:
        return None
    try:
        parsed = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped
    return str(parsed)


def _local_ip_for(target_host):
    if not isinstance(target_host, str):
        return None
    target = target_host.strip()
    if not target or target in {"<HEAD_IP>", "0.0.0.0", "::"}:
        return None
    try:
        from sparkrun.utils.net import local_ip_for

        resolved = _normalize_ip(local_ip_for(target))
        if resolved:
            return resolved
    except Exception:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((target, 9))
            return _normalize_ip(sock.getsockname()[0])
    except OSError:
        return None


def _get_local_ips():
    try:
        from sparkrun.utils.net import get_local_ips

        raw = get_local_ips()
    except Exception:
        raw = set()
        try:
            raw = {info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None)}
        except OSError:
            raw = set()
    addresses = set()
    for value in raw:
        normalized = _normalize_ip(value)
        if normalized is None:
            continue
        if not ipaddress.ip_address(normalized).is_loopback:
            addresses.add(normalized)
    return sorted(addresses)


def _sparkrun_proxy_trusted_ips(target_host=None):
    try:
        if not _sparkrun_proxy_running():
            return []
    except Exception:
        return []
    target = target_host.strip() if isinstance(target_host, str) else ""
    if target:
        resolved = _local_ip_for(target)
        if resolved:
            return [resolved]
    addresses = _get_local_ips()
    if addresses:
        return addresses
    print(
        "flare-glp: sparkrun proxy is running but no proxy node IP could be determined; omitting --trusted-proxies",
        file=sys.stderr,
    )
    return []


def _size_is_zero(value) -> bool:
    text = str(value).strip()
    digits = 0
    while digits < len(text) and (text[digits].isdigit() or text[digits] == "."):
        digits += 1
    number, suffix = text[:digits], text[digits:].strip().upper()
    if suffix not in {"", "B", "K", "KB", "KIB", "M", "MB", "MIB", "G", "GB", "GIB", "T", "TB", "TIB"}:
        return False
    try:
        return float(number) == 0.0
    except ValueError:
        return False


def _text(value, key: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value or "\n" in value or "\r" in value:
        raise ValueError(f"{key} must be a nonempty single-line string")
    return value


def _integer(value, key: str, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"{key} must be an integer >= {minimum}")
    try:
        result = int(value)
    except ValueError as exc:
        raise ValueError(f"{key} must be an integer >= {minimum}") from exc
    if result < minimum:
        raise ValueError(f"{key} must be an integer >= {minimum}")
    return result


def _kv_cache_limit(value) -> str:
    if isinstance(value, str) and value in {"memory", "context", "concurrency"}:
        return value
    if isinstance(value, bool):
        raise ValueError("kv_cache_limit must be one of memory, context, concurrency, or a positive token count")
    if isinstance(value, int):
        tokens = value
    elif isinstance(value, str) and value.isascii() and value.isdigit():
        tokens = int(value)
    else:
        raise ValueError("kv_cache_limit must be one of memory, context, concurrency, or a positive token count")
    if tokens <= 0 or tokens > 2**64 - 1:
        raise ValueError("kv_cache_limit token count must be a positive 64-bit integer")
    return str(tokens)


def _positive_float(value, key: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{key} must be a finite number > 0")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be a finite number > 0") from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{key} must be a finite number > 0")
    return number


def _metric_fields():
    return (
        ("prefill_tokens", "prefill_tokens_total", "tokens", "counter"),
        ("generated_tokens", "generated_tokens_total", "tokens", "counter"),
        ("active", "active_requests", "requests", "gauge"),
        ("pending", "pending_requests", "requests", "gauge"),
        ("completed", "requests_completed_total", "requests", "counter"),
        ("failed", "requests_failed_total", "requests", "counter"),
        ("cached_pages", "kv_cached_pages", "pages", "gauge"),
        ("free_pages", "kv_free_pages", "pages", "gauge"),
        ("total_pages", "kv_total_pages", "pages", "gauge"),
        ("page_tokens", "kv_page_tokens", "tokens/page", "gauge"),
        ("reused_tokens", "prefix_reused_tokens_total", "tokens", "counter"),
        ("accepted_drafts", "accepted_drafts_total", "drafts", "counter"),
        ("draft_rounds", "draft_rounds_total", "rounds", "counter"),
        ("verification_drafts", "verification_drafts_total", "drafts", "counter"),
        ("verification_rounds", "verification_rounds_total", "rounds", "counter"),
        ("verify_steps", "verification_steps_total", "steps", "counter"),
        ("host_hits", "host_cache_hits_total", "requests", "counter"),
        ("host_reused_tokens", "host_cache_reused_tokens_total", "tokens", "counter"),
        ("host_bytes_in", "host_cache_bytes_in_total", "bytes", "counter"),
        ("host_bytes_out", "host_cache_bytes_out_total", "bytes", "counter"),
        ("host_memory_records", "host_cache_memory_records", "records", "gauge"),
        ("host_disk_records", "host_cache_disk_records", "records", "gauge"),
    )


def _decode_metrics(payload):
    from sparkrun.plugins import RuntimeMetric

    if not isinstance(payload, dict) or not {"prefill_tokens", "generated_tokens", "active", "pending"} <= payload.keys():
        raise ValueError("Expected Flare serving metrics")
    metrics = []
    for source, name, unit, kind in _metric_fields():
        if source in payload:
            value = payload[source]
            if type(value) is not int or value < 0:
                raise ValueError("Expected nonnegative integer for " + source)
            metrics.append(RuntimeMetric(name, value, unit, kind))
    first = payload.get("first_response")
    if first is not None:
        if not isinstance(first, dict):
            raise ValueError("Invalid first-response metrics")
        value = first.get("median_seconds")
        if value is not None:
            if type(value) not in (int, float) or value < 0:
                raise ValueError("Invalid first-response latency")
            metrics.append(RuntimeMetric("first_response_median_seconds", value, "seconds"))
        for field, unit in (("samples", "samples"), ("window_seconds", "seconds"), ("capacity", "samples")):
            if field in first:
                if type(first[field]) is not int or first[field] < 0:
                    raise ValueError("Invalid first-response " + field)
                metrics.append(RuntimeMetric("first_response_" + field, first[field], unit))
        if "truncated" in first:
            if type(first["truncated"]) is not bool:
                raise ValueError("Invalid first-response truncation")
            metrics.append(RuntimeMetric("first_response_truncated", int(first["truncated"]), "boolean"))
    return tuple(metrics)


class FlareGlpRuntime(RuntimePlugin):
    """Serve one visible GPU per host with Flare and optional GLP proxy sidecar."""

    runtime_name = "flare-glp"
    requires_capability = frozenset({"cuda"})
    readiness_styles = ("openai-chat-stream-v1",)
    readiness_health_path = "/health"

    def get_family(self):
        # Preserve the existing export script's runtime-cache leaf
        # (runtime-cache/vllm/<model_key>/flare) and HF model distribution.
        return "vllm"

    def runtime_metrics_spec(self, context):
        from sparkrun.plugins import RuntimeMetricRatio, RuntimeMetricsSpec

        return RuntimeMetricsSpec(
            "/metrics?format=json",
            _decode_metrics,
            (
                RuntimeMetricRatio("flare.accepted_drafts_per_round", "accepted_drafts_total", "draft_rounds_total", "drafts/round"),
                RuntimeMetricRatio("flare.planned_draft_depth", "verification_drafts_total", "verification_rounds_total", "drafts/round"),
            ),
        )

    def default_executor(self):
        return "flare-glp-docker"

    def default_executor_config(self):
        # The upstream image's executable ENTRYPOINT cannot run sleep/bash.
        return {"network": "host", "entrypoint": "", "gpu_access_mode": "gpus", "ulimit": ["nofile=65535:65535", "memlock=-1:-1"]}

    def default_image_for(self, host_hardware=None):
        return None

    def resolve_container(self, recipe, *, host_hardware=None):
        return recipe.container or ""

    def known_config_keys(self):
        return (
            frozenset(_FLAGS)
            | frozenset(_UNSUPPORTED)
            | frozenset(_PARALLELISM)
            | frozenset(_GLP_KEYS)
            | {
                "package_path",
                "package_filename",
                "roce_ring",
                "roce_chain",
                "gpu_memory_utilization",
                "max_model_len",
                "rendezvous_port",
            }
        )

    def serve_flag_map(self):
        return {**_FLAGS, "gpu_memory_utilization": "--memory-limit"}

    def native_api_options(self):
        return list(_APIS)

    def native_apis(self, recipe):
        if (getattr(recipe, "metadata", None) or {}).get("native_apis") is None:
            return list(_APIS)
        return super().native_apis(recipe)

    def version_commands(self):
        return {"flare": "flare --version", "flare-glp-proxy": "flare-glp-proxy --version"}

    def _resolve_executor(self):
        executor = super()._resolve_executor()
        if executor.executor_name != "flare-glp-docker":
            raise ValueError("flare-glp requires executor: flare-glp-docker for coordinated shutdown; update the recipe/cluster executor")
        return executor

    def cluster_strategy(self):
        return "native"

    def native_rendezvous_port(self, recipe, overrides=None, *, num_nodes=1, init_port=25000):
        # Peers retry themselves. An empty TCP readiness probe is not a valid
        # Flare rank handshake; start peers immediately instead.
        return None

    def managed_rendezvous_flags(self):
        return ("--rank", "--rendezvous")

    def world_size(self, parallelism, *, recipe, cluster):
        for key in _PARALLELISM[1:]:
            if _integer(getattr(parallelism, key, 1), key) != 1:
                raise ValueError("flare-glp supports tensor parallelism only, with one GPU per host")
        tp = _integer(parallelism.tensor_parallel, "tensor_parallel")
        self._validated_config(recipe, {"tensor_parallel": tp})
        return tp

    def _rendezvous_port(self, recipe, overrides):
        value = recipe.build_config_chain(overrides).get("rendezvous_port")
        if value is None:
            return None
        port = _integer(value, "rendezvous_port")
        if port > 65535:
            raise ValueError("rendezvous_port must be between 1 and 65535")
        return port

    def _container_hf_hub_cache(self):
        get_env = getattr(self, "get_extra_env", None)
        env = get_env() if callable(get_env) else {}
        if isinstance(env, dict):
            hub = env.get("HF_HUB_CACHE")
            if isinstance(hub, str) and hub.startswith("/") and hub.strip("/"):
                return hub.rstrip("/")
            home = env.get("HF_HOME")
            if isinstance(home, str) and home.startswith("/") and home.strip("/"):
                return home.rstrip("/") + "/hub"
        return "/cache/huggingface/hub"

    def _published_package(self, source):
        repo_dir = "models--" + source["repository"].replace("/", "--")
        return str(
            PurePosixPath(self._container_hf_hub_cache())
            / repo_dir
            / "flare-glp-materialized"
            / source["revision"]
            / "model.safetensors"
        )

    def _validated_config(self, recipe, overrides=None):
        config = recipe.build_config_chain(overrides)
        if not recipe.container:
            raise ValueError("flare-glp requires an explicit container image")
        if recipe.builder:
            raise ValueError("flare-glp serves an existing container; builder is not supported")
        if recipe.command:
            raise ValueError("flare-glp uses structured serving options; command templates are not supported")
        tp = _integer(config.get("tensor_parallel") if config.get("tensor_parallel") is not None else 1, "tensor_parallel")
        min_nodes = getattr(recipe, "min_nodes", 1) or 1
        if min_nodes > tp:
            raise ValueError("min_nodes cannot exceed tensor_parallel (one GPU per host)")
        if recipe.executor and recipe.executor != "flare-glp-docker":
            raise ValueError("flare-glp requires executor: flare-glp-docker for coordinated shutdown")
        if tp > 16:
            raise ValueError("flare-glp supports at most 16 hosts")
        mode = getattr(recipe, "mode", None)
        if mode == "solo" and tp != 1:
            raise ValueError("single-GPU solo mode requires tensor_parallel: 1; use mode: cluster for multiple hosts")
        if mode == "cluster" and tp < 2:
            raise ValueError("cluster mode requires tensor_parallel >= 2")
        for key in ("roce_ring", "roce_chain", "roce_switch_only"):
            if config.get(key) is not None and not isinstance(config[key], bool):
                raise ValueError(f"{key} must be a boolean")
            if config.get(key) and tp < 2:
                raise ValueError(f"{key} requires multiple hosts")
        if config.get("roce_ring") and config.get("roce_chain"):
            raise ValueError("roce_ring and roce_chain conflict")
        for key in _PARALLELISM[1:]:
            value = config.get(key)
            if value is not None and _integer(value, key) != 1:
                raise ValueError("flare-glp supports tensor parallelism only, with one GPU per host")
        for key, reason in _UNSUPPORTED.items():
            if config.get(key) is not None:
                raise ValueError(f"{key} is unsupported: {reason}")
        max_model_len = config.get("max_model_len")
        if max_model_len is not None:
            _integer(max_model_len, "max_model_len")
        self._rendezvous_port(recipe, overrides)
        published = _published_source(recipe)

        package_path = config.get("package_path")
        if published is not None:
            if package_path is not None:
                raise ValueError("flare_glp.source resolves package_path from the configured HF cache; remove package_path")
            package = self._published_package(published)
        elif package_path is not None:
            package_path = _text(package_path, "package_path")
            pp = PurePosixPath(package_path)
            if not pp.is_absolute() or pp == PurePosixPath("/") or ".." in pp.parts or pp.suffix not in {"", ".safetensors"}:
                raise ValueError("package_path must be an absolute .safetensors path")
            package = str(pp)
        else:
            if getattr(recipe, "model_revision", None):
                raise ValueError("model_revision is not used for pre-placed packages; select an immutable package directory")
            directory = _text(getattr(recipe, "model", ""), "model")
            root = PurePosixPath(directory)
            if not root.is_absolute() or root == PurePosixPath("/") or ".." in root.parts or root.suffix == ".safetensors":
                raise ValueError("model must be an absolute package directory; select its primary file with package_filename (or set package_path)")
            filename = _text("model.safetensors" if config.get("package_filename") is None else config.get("package_filename"), "package_filename")
            relative = PurePosixPath(filename)
            if relative.is_absolute() or ".." in relative.parts or filename in {".", ".."} or relative.suffix not in {"", ".safetensors"}:
                raise ValueError("package_filename must be a relative .safetensors or extensionless packed-core filename inside model")
            path_override = getattr(getattr(recipe, "cluster_config", None), "resolved_model_path", None)
            if path_override and path_override != directory:
                raise ValueError("set model to the package directory directly instead of cluster_config.resolved_model_path")
            package = str(root / relative)

        values = {key: config.get(key) for key in _FLAGS}
        if values["core_cache"] is None:
            values["core_cache"] = _DEFAULT_CORE_CACHE
        glp_requested = config.get("steered_model_name") is not None
        if glp_requested:
            glp = {}
            glp["steered_model_name"] = _text(config.get("steered_model_name"), "steered_model_name")
            served = values["served_model_name"]
            if served is None:
                raise ValueError("steered_model_name requires served_model_name")
            served = _text(served, "served_model_name")
            if glp["steered_model_name"] == served:
                raise ValueError("steered_model_name must differ from served_model_name")
            alpha = config.get("steered_alpha")
            glp["steered_alpha"] = 1.0 if alpha is None else _positive_float(alpha, "steered_alpha")
            glp["steering_param"] = _text(
                "steering_scale" if config.get("steering_param") is None else config.get("steering_param"), "steering_param"
            )
            allow_override = config.get("allow_alpha_override")
            if allow_override is None:
                allow_override = True
            if not isinstance(allow_override, bool):
                raise ValueError("allow_alpha_override must be a boolean")
            glp["allow_alpha_override"] = allow_override
            glp["max_body_bytes"] = _integer(
                134217728 if config.get("max_body_bytes") is None else config.get("max_body_bytes"), "max_body_bytes"
            )
            timeout = config.get("proxy_startup_timeout")
            if timeout is None:
                timeout = "180s"
            elif isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and math.isfinite(timeout) and timeout > 0:
                timeout = f"{timeout}s"
            glp["proxy_startup_timeout"] = _text(timeout, "proxy_startup_timeout")
            glp["internal_host"] = _text(
                "127.0.0.1" if config.get("internal_host") is None else config.get("internal_host"), "internal_host"
            )
            glp["internal_port"] = _integer(
                18000 if config.get("internal_port") is None else config.get("internal_port"), "internal_port"
            )
            if glp["internal_port"] > 65535:
                raise ValueError("internal_port must be between 1 and 65535")
            request_log = config.get("request_log")
            if request_log is None:
                request_log = True
            if not isinstance(request_log, bool):
                raise ValueError("request_log must be a boolean")
            glp["request_log"] = request_log
            no_log_path = config.get("no_log_path")
            if no_log_path is None:
                no_log_path = list(_DEFAULT_NO_LOG_PATH)
            elif isinstance(no_log_path, str):
                no_log_path = [no_log_path]
            if not isinstance(no_log_path, list):
                raise ValueError("no_log_path must be a path or list of paths")
            glp["no_log_path"] = [_text(path, "no_log_path") for path in no_log_path]
        else:
            glp = None
            if any(config.get(key) is not None for key in _GLP_KEYS if key != "steered_model_name"):
                raise ValueError("steered_model_name is required when GLP proxy settings are set")

        values["host"] = values["host"] if values["host"] is not None else "0.0.0.0"
        values["port"] = _integer(values["port"] if values["port"] is not None else 8000, "port")
        if values["port"] > 65535:
            raise ValueError("port must be between 1 and 65535")
        if glp is not None and glp["internal_port"] == values["port"]:
            raise ValueError("internal_port must differ from port")
        if glp is not None and values["no_advertise"] is None:
            values["no_advertise"] = True
        if values["api_key_file"] is None:
            env = getattr(recipe, "env", None) or {}
            if str(env.get("FLARE_AUTH", "0")) == "1":
                values["api_key_file"] = "/cache/runtime/flare/run/api-key"
        for key in _POSITIVE_INTS | {"mtp_draft_tokens"}:
            if values[key] is not None:
                values[key] = _integer(values[key], key, 0 if key == "mtp_draft_tokens" else 1)
        for key in _BOOLS:
            if values[key] is not None and not isinstance(values[key], bool):
                raise ValueError(f"{key} must be a boolean")
        for first, second in (
            ("mtp_adaptive_verification", "no_mtp_adaptive_verification"),
            ("embedding_table_resident_scales", "no_embedding_table_resident_scales"),
            ("mtp_verification_token_budget", "mtp_max_verification_token_budget"),
        ):
            if values[first] and values[second]:
                raise ValueError(f"{first} and {second} conflict")
        if values["prefix_cache_pool_ca"] is not None and not values["prefix_cache_pool"]:
            raise ValueError("prefix_cache_pool_ca requires prefix_cache_pool")
        for key, choices in _CHOICES.items():
            if values[key] is not None and (not isinstance(values[key], (str, int)) or values[key] not in choices):
                raise ValueError(f"{key} must be one of {', '.join(map(str, sorted(choices)))}")
        if values["kv_cache_limit"] is not None:
            values["kv_cache_limit"] = _kv_cache_limit(values["kv_cache_limit"])
        if values["embedding_table_storage"] == "ram":
            if values["embedding_table_cache_size"] is not None and not _size_is_zero(values["embedding_table_cache_size"]):
                raise ValueError("embedding row cache requires disk table storage")
            if values["embedding_table_resident_scales"]:
                raise ValueError("resident embedding scales require disk table storage; RAM storage already retains all planes")
            if values["embedding_table_workers"] is not None:
                raise ValueError("embedding table workers require disk storage")
        for key in _FLOATS:
            value = values[key]
            if value is None:
                continue
            try:
                number = float(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{key} must be a finite number") from exc
            if isinstance(value, bool) or not math.isfinite(number) or number < 0:
                raise ValueError(f"{key} must be a finite nonnegative number")
            if key == "mtp_adaptive_verification_alpha" and number == 0:
                raise ValueError(f"{key} must be greater than zero")
            if key == "scheduler_checkpoint_extra_work_fraction" and number > 1:
                raise ValueError(f"{key} must be between zero and one")
            values[key] = number
        fraction = config.get("gpu_memory_utilization")
        if fraction is not None:
            if values["memory_limit"] is not None:
                raise ValueError("choose memory_limit or gpu_memory_utilization, not both")
            if isinstance(fraction, bool):
                raise ValueError("gpu_memory_utilization must be a fraction > 0 and <= 1")
            try:
                fraction = float(fraction)
            except (TypeError, ValueError) as exc:
                raise ValueError("gpu_memory_utilization must be a fraction > 0 and <= 1") from exc
            if not 0 < fraction <= 1:
                raise ValueError("gpu_memory_utilization must be a fraction > 0 and <= 1")
            values["memory_limit"] = str(fraction)
        publishers = values["publisher_keys"]
        if publishers is not None:
            if isinstance(publishers, str):
                publishers = [publishers]
            if not isinstance(publishers, list):
                raise ValueError("publisher_keys must be a path or list of paths")
            values["publisher_keys"] = [_text(path, "publisher_keys") for path in publishers]
        if published is not None:
            if values["trust_store"] is None:
                values["trust_store"] = "/cache/runtime/flare/trust/trust.toml"
            if values["publisher_keys"] is None:
                values["publisher_keys"] = ["/cache/runtime/flare/trust/publisher.json"]
            if len(values["publisher_keys"]) != 1:
                raise ValueError("flare_glp published source requires exactly one publisher_keys path")
        for key, value in values.items():
            if (
                value is not None
                and key not in _BOOLS
                and key not in (_POSITIVE_INTS | _FLOATS | {"port", "mtp_draft_tokens", "publisher_keys"})
            ):
                if key in _SIZES and isinstance(value, (int, float)) and not isinstance(value, bool):
                    values[key] = str(value)
                else:
                    _text(value, key)
        return package, values, glp

    def validate_recipe(self, recipe):
        issues = super().validate_recipe(recipe)
        try:
            self._validated_config(recipe)
        except (TypeError, ValueError) as exc:
            issues.append(self.recipe_error(str(exc)))
        return issues

    def prepare(self, recipe, hosts, config=None, dry_run=False, transfer_mode="auto", overrides=None):
        self._validated_config(recipe, overrides)
        self._validate_topology(recipe, overrides, len(hosts))
        self._launch_hosts = tuple(hosts or ())

    def _validate_topology(self, recipe, overrides, num_nodes, placement=None):
        config = recipe.build_config_chain(overrides)
        tp = _integer(config.get("tensor_parallel") if config.get("tensor_parallel") is not None else 1, "tensor_parallel")
        if num_nodes != tp:
            raise ValueError(f"flare-glp requires exactly {tp} hosts for tensor_parallel: {tp}, one GPU per host")
        if placement is not None:
            slots = placement.by_rank
            if len(slots) != tp or len({slot.host for slot in slots}) != tp:
                raise ValueError("flare-glp requires one rank on each distinct host")

    def _run_cluster(self, hosts, image, serve_command="", recipe=None, overrides=None, **kwargs):
        executor = self._resolve_executor()
        if executor.config.network != "host":
            raise ValueError("multi-host flare-glp requires executor_config.network: host")
        if not executor.config.privileged and not any(
            str(device).split(":")[0] == "/dev/infiniband" for device in executor.config.devices or ()
        ):
            raise ValueError("multi-host flare-glp requires /dev/infiniband in executor_config.devices")
        return self._run_native_cluster(hosts, image, serve_command, recipe, overrides, **kwargs)

    def _stop_solo(self, host, cluster_id="sparkrun0", config=None, dry_run=False):
        return _stop_ranked(self._resolve_executor(), [host], cluster_id, config, dry_run, solo=True)

    def _stop_cluster(self, hosts, cluster_id, config=None, dry_run=False, **kwargs):
        return _stop_ranked(self._resolve_executor(), hosts, cluster_id, config, dry_run)

    def _append_flags(self, argv, values, skip_keys, *, peer):
        skip = set(skip_keys)
        if peer:
            skip.update(_HEAD_ONLY)
        if "gpu_memory_utilization" in skip:
            skip.add("memory_limit")
        for key, flag in _FLAGS.items():
            value = values[key]
            if key in skip or value is None:
                continue
            if key in _BOOLS:
                if value:
                    argv.append(flag)
            elif key == "publisher_keys":
                for path in value:
                    argv.extend([flag, path])
            elif key in _EQUAL_FLAGS:
                argv.append(f"{flag}={value}")
            else:
                argv.extend([flag, str(value)])
        return argv

    def _with_published_stage(self, command, recipe, package, values, rank):
        source = _published_source(recipe)
        if source is None:
            return command
        trust_store = values.get("trust_store")
        publisher_keys = values.get("publisher_keys")
        if not trust_store or not isinstance(publisher_keys, list) or len(publisher_keys) != 1:
            raise ValueError("flare_glp published source requires trust_store and one publisher_keys path")
        stage = shlex.join(published_source_stage_argv(source, package, trust_store, publisher_keys[0], rank))
        return stage + " && " + command

    def _plain_command(self, package, values, skip_keys, *, peer=False):
        argv = self._append_flags(["exec", "flare", "run", package, "--gpus", "0"], values, skip_keys, peer=peer)
        return shlex.join(argv)

    def _launch_host(self):
        hosts = getattr(self, "_launch_hosts", ())
        if hosts:
            first = hosts[0]
            if isinstance(first, str) and first.strip():
                return first.strip()
        return None

    def _proxy_target_host(self, hosts=None, head_ip=None):
        if hosts:
            for host in hosts:
                if isinstance(host, str) and host.strip():
                    return host.strip()
        cached = self._launch_host()
        if cached:
            return cached
        if isinstance(head_ip, str):
            value = head_ip.strip()
            if value and value != "<HEAD_IP>":
                return value
        return None

    def _proxy_argv(self, values, glp, target_host=None):
        argv = [
            "flare-glp-proxy",
            "--listen",
            f"{values['host']}:{values['port']}",
            "--upstream",
            f"http://{glp['internal_host']}:{glp['internal_port']}",
            "--primary-model",
            values["served_model_name"],
            "--steered-model",
            glp["steered_model_name"],
            "--param-name",
            glp["steering_param"],
            "--steered-alpha",
            str(glp["steered_alpha"]),
            "--allow-alpha-override",
            "true" if glp["allow_alpha_override"] else "false",
            "--max-body-bytes",
            str(glp["max_body_bytes"]),
            "--startup-timeout",
            glp["proxy_startup_timeout"],
        ]
        if values["api_key_file"] is not None:
            argv.extend(["--api-key-file", values["api_key_file"]])
        if not glp["request_log"]:
            argv.append("--no-request-log")
        for path in glp["no_log_path"]:
            argv.extend(["--no-log-path", path])
        trusted = _sparkrun_proxy_trusted_ips(target_host)
        if trusted:
            argv.extend(["--trusted-proxies", ",".join(trusted)])
        return argv

    def _glp_command(
        self, package, values, glp, recipe, overrides, skip_keys, *, peer=False, rank=0, rendezvous=None, target_host=None
    ):
        flare_values = dict(values)
        if not peer:
            flare_values["host"] = glp["internal_host"]
            flare_values["port"] = glp["internal_port"]
        argv = self._append_flags(["flare", "run", package, "--gpus", "0"], flare_values, skip_keys, peer=peer)
        if rendezvous is not None:
            argv.extend(["--rank", str(rank), "--rendezvous", rendezvous])
        config = recipe.build_config_chain(overrides)
        for key in ("roce_ring", "roce_chain"):
            if config.get(key):
                argv.append("--" + key.replace("_", "-"))
        proxy = [] if peer else self._proxy_argv(values, glp, target_host=target_host)
        role = "worker" if peer else "head"
        command = shlex.join(
            ["exec", "bash", "-c", _SUPERVISOR_SCRIPT, "flare-glp-supervisor", role, str(len(argv)), *argv, *proxy]
        )
        return self._with_published_stage(command, recipe, package, values, rank)

    def generate_node_command(
        self, recipe, overrides, head_ip, num_nodes, node_rank, init_port=25000, skip_keys=frozenset(), hosts=None, placement=None
    ):
        self._validate_topology(recipe, overrides, num_nodes, placement)
        if not 0 <= node_rank < num_nodes or num_nodes < 2:
            raise ValueError("invalid multi-host rank")
        address = _text(head_ip, "head_ip")
        if address != "<HEAD_IP>" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", address):
            raise ValueError("head_ip must be an IPv4 address or hostname")
        port = self._rendezvous_port(recipe, overrides)
        if port is None:
            port = _integer(init_port, "init_port")
        if port > 65535:
            raise ValueError("init_port must be <= 65535")
        package, values, glp = self._validated_config(recipe, overrides)
        if glp is not None:
            target_host = None
            if node_rank == 0:
                target_host = self._proxy_target_host(hosts, None if address == "<HEAD_IP>" else address)
            return self._glp_command(
                package,
                values,
                glp,
                recipe,
                overrides,
                skip_keys,
                peer=node_rank > 0,
                rank=node_rank,
                rendezvous=f"{address}:{port}",
                target_host=target_host,
            )
        command = self._plain_command(package, values, skip_keys, peer=node_rank > 0)
        command += " " + shlex.join(["--rank", str(node_rank), "--rendezvous", f"{address}:{port}"])
        for key in ("roce_ring", "roce_chain"):
            if recipe.build_config_chain(overrides).get(key):
                command += " --" + key.replace("_", "-")
        return self._with_published_stage(command, recipe, package, values, node_rank)

    def generate_command(self, recipe, overrides, is_cluster, num_nodes=1, head_ip=None, skip_keys=frozenset()):
        self._validate_topology(recipe, overrides, num_nodes)
        if is_cluster:
            return self.generate_node_command(recipe, overrides, head_ip or "127.0.0.1", num_nodes, 0, skip_keys=skip_keys)
        if num_nodes != 1:
            raise ValueError("multi-host packages require cluster mode")
        package, values, glp = self._validated_config(recipe, overrides)
        if glp is not None:
            return self._glp_command(
                package,
                values,
                glp,
                recipe,
                overrides,
                skip_keys,
                peer=False,
                rank=0,
                rendezvous=None,
                target_host=self._proxy_target_host(),
            )
        return self._with_published_stage(
            self._plain_command(package, values, skip_keys), recipe, package, values, 0
        )


class FlareGlpDockerExecutor(DockerExecutor):
    """Docker lifecycle with coordinated Flare-GLP shutdown."""

    executor_name = "flare-glp-docker"

    def _teardown(self, names, *, remove=True):
        try:
            from sparkrun.plugins import get_application_profile
        except ImportError:
            from sparkrun.core.application_profile import get_application_profile

        payload = json.dumps({"names": list(names), "owner": get_application_profile().id, "remove": remove})
        return shlex.join(["python3", "-c", _SHUTDOWN_SCRIPT, payload])

    def generate_exec_serve_script(self, container_name, serve_command, env=None, detached=True, volumes=None, *, sparkrun_labels=None):
        prologue = (
            'printf "%s\\n" "$$" > /tmp/sparkrun_serve.pid\n'
            "read -r _flare_stat < /proc/$$/stat\n"
            "_flare_stat=${_flare_stat##*) }\n"
            'read -r -a _flare_fields <<< "$_flare_stat"\n'
            'printf "%s\\n" "${_flare_fields[19]}" > /tmp/sparkrun_flare.start\n'
        )
        script = super().generate_exec_serve_script(
            container_name, prologue + serve_command, env, detached, volumes, sparkrun_labels=sparkrun_labels
        )
        # The minimal upstream image provides Bash's kill builtin, but no
        # external kill executable. Keep core's launch/watchdog behavior and
        # adapt only its Docker liveness probe to use the available builtin.
        return script.replace(
            f"docker exec {shlex.quote(container_name)} kill -0",
            f"docker exec {shlex.quote(container_name)} bash -c 'kill \"$@\"' flare-process-probe -0",
        )

    def stop_cmd(self, container_name, force=True):
        return self._teardown([container_name], remove=force)

    def teardown_script(self, container_names):
        return self._teardown(container_names) + "\n"


def _stop_ranked(executor, hosts, cluster_id, config, dry_run, *, solo=False):
    from sparkrun.orchestration.primitives import build_ssh_kwargs, cleanup_containers_by_host

    for rank, host in enumerate(hosts):
        name = executor.container_name(cluster_id, "solo") if solo else executor.node_container_name(cluster_id, rank)
        results = cleanup_containers_by_host(
            {host: [name]}, executor=executor, dry_run=dry_run, ssh_kwargs=build_ssh_kwargs(config)
        )
        result = results.get(host)
        if result is None or not result.success:
            return result.returncode if result is not None else 1
    return 0

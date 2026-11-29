#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# head-boot.sh — Run run-arm.sh on the head node, where every sparkrun launch belongs.
#
# Takes the same arguments as run-arm.sh and passes them through. The head is
# ${SPARKRUN_HEAD_HOST:-${WOPR_HEAD_NODE:-}}; there is no default, because a tracked file
# may not carry a cluster address. The remote checkout is
# ${SPARKRUN_RUN_FROM_DIR:-$HOME/src/sparkrun-recipe-registry} on the head; on the head
# itself the launcher beside this script is used, so a checkout anywhere works.
#
#   head-boot.sh -n <run-arm args>   print the ssh command instead of running it
#   head-boot.sh <run-arm args>      run it on the head, or locally when already there

set -euo pipefail

dry_run=false
args=()
for arg; do
  case "$arg" in
    -n) dry_run=true ;;
    *)  args+=("$arg") ;;
  esac
done

head=${SPARKRUN_HEAD_HOST:-${WOPR_HEAD_NODE:-}}
if [ -z "$head" ]; then
  echo "head-boot: set SPARKRUN_HEAD_HOST or WOPR_HEAD_NODE to the head node" >&2
  exit 2
fi

# "Already on the head" is an address question: the head must resolve to one of this host's
# own addresses. Comparing `hostname` to an address never matched.
if ! resolved=$(getent ahostsv4 "$head" 2>/dev/null); then
  echo "head-boot: cannot resolve head '$head' (SPARKRUN_HEAD_HOST/WOPR_HEAD_NODE)" >&2
  exit 2
fi
head_addrs=$(printf '%s\n' "$resolved" | awk 'NF {print $1}' | sort -u)
if [ -z "$head_addrs" ]; then
  echo "head-boot: '$head' has no IPv4 address" >&2
  exit 2
fi
if ! own_addrs=$(hostname -I 2>/dev/null); then
  echo "head-boot: cannot read this host's own addresses (hostname -I)" >&2
  exit 2
fi
for addr in $head_addrs; do
  for own in $own_addrs; do
    if [ "$addr" = "$own" ]; then
      here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
      exec "$here/run-arm.sh" "${args[@]}"
    fi
  done
done

if [ -n "${SPARKRUN_RUN_FROM_DIR:-}" ]; then
  launcher="$(printf '%q' "$SPARKRUN_RUN_FROM_DIR")/tools/run-arm.sh"
else
  # $HOME is expanded by the head's shell, not here.
  launcher='$HOME/src/sparkrun-recipe-registry/tools/run-arm.sh'
fi
remote_cmd=$launcher
for arg in "${args[@]}"; do
  remote_cmd+=" $(printf '%q' "$arg")"
done

target=$head
if [ -n "${WOPR_USERNAME:-}" ]; then
  target="$WOPR_USERNAME@$head"
fi

ssh_cmd=(ssh -o ConnectTimeout=10 -o BatchMode=yes "$target" "$remote_cmd")
if [ "$dry_run" = true ]; then
  printf 'ssh -o ConnectTimeout=10 -o BatchMode=yes %q %q\n' "$target" "$remote_cmd"
  exit 0
fi
"${ssh_cmd[@]}"

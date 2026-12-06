#!/usr/bin/env bash
# Thin operator entry point for probe.py. Deliberately NOT listed in any
# recipe's `mods:`: a mod is pre_exec, which runs before the serve exists.
# The later wiring starts it from pre_exec in the background with
# `--wait-for-ready <seconds>` (the support boot reaps the workload as soon as
# readiness is seen), writing its JSON/transcripts to the receipt directory.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "${here}/probe.py" "$@"

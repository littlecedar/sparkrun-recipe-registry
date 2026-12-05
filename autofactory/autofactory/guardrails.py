"""Live host-safety guardrail proof for waived memory-risky placements.

Head node ``.30`` (or any node configured with ``memory_risky_exclude = true``)
is a normal worker node for safe shapes, but memory-risky shapes (4+ ranks or
``memory_risky = true``) exclude it by default because a global OOM there takes
down SSH, networking, and BeeGFS services for the whole cluster.

Waiving that exclusion requires an explicit named window AND live lease-time
proof via read-only SSH probes:
1. ``earlyoom`` is actively running, NOT in dry-run mode (``-n`` / ``--dryrun``),
   and explicitly enables both memory (``-m`` / ``--mem-percent``) and swap
   (``-s`` / ``--swap-percent``) kill thresholds (> 0).
2. ``OOMScoreAdjust`` is strictly negative (< 0) on every critical host and
   BeeGFS unit: ``ssh.service``, ``NetworkManager.service``,
   ``user@1000.service``, ``beegfs-mgmtd.service``, ``beegfs-meta.service``,
   and ``beegfs-storage.service``.

Every probe fails closed: SSH ``no_probe``, missing processes, dry-run flags,
unreadable unit properties, or non-negative OOM scores raise
:class:`GuardrailError`.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Any

from .config import NodeConfig
from .models import AutofactoryError, utc_now_iso
from .ssh import SSHTransport

CRITICAL_UNITS: tuple[str, ...] = (
    "ssh.service",
    "NetworkManager.service",
    "user@1000.service",
    "beegfs-mgmtd.service",
    "beegfs-meta.service",
    "beegfs-storage.service",
)

WINDOW_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_DRYRUN_FLAGS = frozenset({"-n", "--dryrun"})


class GuardrailError(AutofactoryError):
    """Raised when a memory-risky waiver fails live guardrail verification."""


@dataclass(frozen=True)
class GuardrailProof:
    """Verified lease-time guardrail proof persisted onto a waived lease."""

    node_id: str
    host: str
    window_name: str
    earlyoom_argv: str
    unit_scores: dict[str, int]
    checked_at: str

    def to_records(self) -> list[dict[str, Any]]:
        """Serialize into JSON-safe audit records for ``leases.guardrail_proof_json``."""
        records: list[dict[str, Any]] = [
            {
                "check": "earlyoom",
                "node_id": self.node_id,
                "host": self.host,
                "window_name": self.window_name,
                "argv": self.earlyoom_argv,
                "checked_at": self.checked_at,
            }
        ]
        for unit, score in self.unit_scores.items():
            records.append(
                {
                    "check": "oom_score_adjust",
                    "node_id": self.node_id,
                    "host": self.host,
                    "unit": unit,
                    "score": score,
                    "checked_at": self.checked_at,
                }
            )
        return records


def validate_window_name(window_name: str, *, node_id: str = "") -> str:
    """Validate that a waiver declares a safe, non-empty single-token window name."""
    cleaned = (window_name or "").strip()
    prefix = f"{node_id}: " if node_id else ""
    if not cleaned:
        raise GuardrailError(
            f"{prefix}waiving memory-risky node exclusion requires an explicit named window"
        )
    if WINDOW_NAME_RE.fullmatch(cleaned) is None:
        raise GuardrailError(
            f"{prefix}invalid waiver window name {window_name!r}; "
            "must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}"
        )
    return cleaned


def _extract_option_value(tokens: list[str], short: str, long: str) -> str:
    for idx, token in enumerate(tokens):
        if token in (short, long) and idx + 1 < len(tokens):
            return tokens[idx + 1]
        if token.startswith(f"{long}="):
            return token.split("=", 1)[1]
    return ""


def _threshold_enabled(raw_value: str) -> bool:
    """Return True when the primary earlyoom threshold term is strictly positive."""
    primary = raw_value.split(",", 1)[0].strip()
    if not primary:
        raise ValueError(f"empty threshold: {raw_value!r}")
    return float(primary) > 0.0


def parse_earlyoom_argv(pgrep_output: str, *, node_label: str) -> str:
    """Verify at least one live, non-dryrun earlyoom process has active thresholds."""
    lines = [line.strip() for line in pgrep_output.splitlines() if line.strip()]
    if not lines:
        raise GuardrailError(
            f"{node_label}: earlyoom is not running; refusing memory-risky waiver"
        )

    dryrun_hits: list[str] = []
    missing_thresholds: list[str] = []
    disabled_thresholds: list[str] = []

    for line in lines:
        tokens = line.split()
        # Drop leading PID token emitted by `pgrep -a`.
        argv_tokens = tokens[1:] if tokens and tokens[0].isdigit() else tokens
        if any(flag in _DRYRUN_FLAGS for flag in argv_tokens):
            dryrun_hits.append(line)
            continue
        mem_val = _extract_option_value(argv_tokens, "-m", "--mem-percent")
        swap_val = _extract_option_value(argv_tokens, "-s", "--swap-percent")
        if not mem_val or not swap_val:
            missing_thresholds.append(line)
            continue
        try:
            enabled = _threshold_enabled(mem_val) and _threshold_enabled(swap_val)
        except ValueError as exc:
            raise GuardrailError(
                f"{node_label}: non-numeric earlyoom threshold in argv: {line!r}"
            ) from exc
        if enabled:
            return line
        disabled_thresholds.append(line)

    if dryrun_hits and not missing_thresholds and not disabled_thresholds:
        raise GuardrailError(
            f"{node_label}: earlyoom is running in dry-run mode ({dryrun_hits!r}); "
            "a non-dryrun earlyoom process is required"
        )
    if disabled_thresholds:
        raise GuardrailError(
            f"{node_label}: every running earlyoom disables a kill threshold: {disabled_thresholds!r}"
        )
    raise GuardrailError(
        f"{node_label}: no non-dryrun earlyoom quotes both -m/--mem-percent and "
        f"-s/--swap-percent thresholds: {lines!r}"
    )


def prove_waiver(
    node: NodeConfig,
    *,
    window_name: str,
    transport: SSHTransport,
    units: tuple[str, ...] = CRITICAL_UNITS,
    timeout: float = 15.0,
) -> GuardrailProof:
    """Run live read-only SSH probes proving host guardrails for a waived node."""
    node_label = f"{node.node_id} ({node.host})"
    clean_window = validate_window_name(window_name, node_id=node.node_id)

    res = transport.run(node, "pgrep -a earlyoom", timeout=timeout)
    if res.no_probe:
        raise GuardrailError(
            f"{node_label}: cannot probe earlyoom over SSH (no_probe): {res.transport_error}"
        )
    if res.returncode != 0 or not res.stdout.strip():
        raise GuardrailError(
            f"{node_label}: earlyoom is not active (pgrep -a earlyoom rc={res.returncode})"
        )
    earlyoom_argv = parse_earlyoom_argv(res.stdout, node_label=node_label)

    unit_scores: dict[str, int] = {}
    for unit in units:
        cmd = f"systemctl show -p OOMScoreAdjust --value {shlex.quote(unit)}"
        unit_res = transport.run(node, cmd, timeout=timeout)
        if unit_res.no_probe:
            raise GuardrailError(
                f"{node_label}: cannot probe OOMScoreAdjust on {unit} (no_probe): "
                f"{unit_res.transport_error}"
            )
        raw_val = unit_res.stdout.strip()
        if unit_res.returncode != 0 or not raw_val:
            raise GuardrailError(
                f"{node_label}: OOMScoreAdjust unreadable on {unit} "
                f"(rc={unit_res.returncode}, output={raw_val!r})"
            )
        try:
            score = int(raw_val.splitlines()[0].strip())
        except (IndexError, ValueError) as exc:
            raise GuardrailError(
                f"{node_label}: non-integer OOMScoreAdjust on {unit}: {raw_val!r}"
            ) from exc
        if score >= 0:
            raise GuardrailError(
                f"{node_label}: OOMScoreAdjust on {unit} is {score}, must be negative (< 0)"
            )
        unit_scores[unit] = score

    return GuardrailProof(
        node_id=node.node_id,
        host=node.host,
        window_name=clean_window,
        earlyoom_argv=earlyoom_argv,
        unit_scores=unit_scores,
        checked_at=utc_now_iso(),
    )

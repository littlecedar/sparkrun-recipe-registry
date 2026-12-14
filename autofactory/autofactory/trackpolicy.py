"""The two discovery-track intake policies, from one accessor.

Slice B runs the passes; slice C backs this module with the live
``stage-policies.json`` store and its three edit surfaces. Until then the
accessor resolves code defaults over the legacy ``[scheduler.intake]`` /
``[scheduler.repin]`` config, and seeds the re-pin switch from the resolved
autonomy class (the class becomes audit-only once the store exists). Only this
module's source changes in C; the scheduler already reads the object it returns.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Mapping

from .intake import IntakePolicy
from .repin import DEFAULT_REPIN_LIMITS, RepinLimits

if TYPE_CHECKING:  # a live class read must never gate module import
    from .autonomy import AutonomyStore


@dataclass(frozen=True)
class RepinPolicy:
    """The re-pin intake stage: its own switch, cadence and ceilings."""

    enabled: bool = True
    # 0 = run every tick, matching the pass's shipped per-tick cadence.
    min_interval_s: float = 0.0
    limits: RepinLimits = field(default_factory=lambda: DEFAULT_REPIN_LIMITS)


@dataclass(frozen=True)
class TrackPolicies:
    """Both tick-driven discovery stages; the scout keeps its scheduled row."""

    intake_new: IntakePolicy = field(default_factory=IntakePolicy)
    intake_repin: RepinPolicy = field(default_factory=RepinPolicy)


def resolve_track_policies(
    *,
    intake: IntakePolicy | None = None,
    repin: RepinLimits | None = None,
    autonomy: "AutonomyStore | None" = None,
) -> TrackPolicies:
    """The live pair: config defaults, with the re-pin switch seeded from the class.

    A missing or unreadable autonomy store leaves the switch on (a fresh install's
    default); once slice C's store exists it is the only authority and this seed
    runs once, at store creation.
    """
    enabled = True
    if autonomy is not None:
        try:
            enabled = bool(autonomy.resolve_classes().get("repin", False))
        except Exception:  # noqa: BLE001 - an unreadable class keeps the fresh-install default
            enabled = True
    return TrackPolicies(
        intake_new=intake or IntakePolicy(),
        intake_repin=RepinPolicy(
            enabled=enabled,
            limits=repin or DEFAULT_REPIN_LIMITS,
        ),
    )


def policy_document(policies: TrackPolicies) -> dict[str, Mapping[str, object]]:
    """The pair as a plain document, the shape slice C's store will persist."""
    return {
        "intake_new": {
            "enabled": policies.intake_new.enabled,
            "min_interval_s": policies.intake_new.min_interval_s,
            "per_tick": policies.intake_new.per_tick,
            "per_day": policies.intake_new.per_day,
            "max_in_flight": policies.intake_new.max_in_flight,
            "min_age_s": policies.intake_new.min_age_s,
            "kinds": list(policies.intake_new.kinds),
        },
        "intake_repin": {
            "enabled": policies.intake_repin.enabled,
            "min_interval_s": policies.intake_repin.min_interval_s,
            **{
                key: int(getattr(policies.intake_repin.limits, key))
                for key in ("per_tick", "per_day", "max_in_flight")
            },
        },
    }

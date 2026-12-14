"""The two discovery-track intake policies and the document they persist as.

The live authority is ``stagepolicy.StagePolicyStore``; this module owns the
policy shape, the strict parser every surface writes through, and the code
defaults. The scheduler reads the store's object once per tick, so a policy edit
applies without a restart.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from .intake import DISCOVERY_KINDS, IntakePolicy
from .models import ItemKind
from .repin import DEFAULT_REPIN_LIMITS, REPIN_LIMIT_KEYS, RepinLimits

STAGES: tuple[str, ...] = ("intake_new", "intake_repin")


@dataclass(frozen=True)
class RepinPolicy:
    """The re-pin intake stage: its own switch, cadence and ceilings."""

    enabled: bool = True
    # 0 = run every tick, matching the pass's shipped per-tick cadence.
    min_interval_s: float = 0.0
    limits: RepinLimits = field(default_factory=lambda: DEFAULT_REPIN_LIMITS)

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> "RepinPolicy":
        """Validate one stored re-pin policy; 0 stays the unbounded sentinel."""
        allowed = {"enabled", "min_interval_s", *REPIN_LIMIT_KEYS}
        unknown = sorted(set(mapping) - allowed)
        if unknown:
            raise ValueError(f"unknown intake_repin key(s): {', '.join(unknown)}")
        enabled = mapping.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("intake_repin.enabled must be true or false")
        interval = _number(mapping, "min_interval_s", 0.0)
        ceilings: dict[str, int] = {}
        sources: dict[str, str] = {}
        for key in REPIN_LIMIT_KEYS:
            ceilings[key] = _integer(mapping, key, 0, minimum=0)
            sources[key] = "file" if key in mapping else "default"
        return cls(
            enabled=enabled,
            min_interval_s=interval,
            limits=RepinLimits(sources=sources, **ceilings),
        )


@dataclass(frozen=True)
class TrackPolicies:
    """Both tick-driven discovery stages; the scout keeps its scheduled row."""

    intake_new: IntakePolicy = field(default_factory=IntakePolicy)
    intake_repin: RepinPolicy = field(default_factory=RepinPolicy)


def _number(mapping: Mapping[str, Any], key: str, default: float) -> float:
    value = mapping.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be a number")
    if float(value) < 0.0:
        raise ValueError(f"{key} must be 0 or more")
    return float(value)


def _integer(mapping: Mapping[str, Any], key: str, default: int, *, minimum: int) -> int:
    value = mapping.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{key} must be an integer")
    if value < minimum:
        raise ValueError(f"{key} must be at least {minimum}")
    return int(value)


def resolve_track_policies(
    *, intake: IntakePolicy | None = None, repin: RepinLimits | None = None
) -> TrackPolicies:
    """The fallback pair: config defaults, for a scheduler with no store.

    The daemon always passes the store's ``policies`` callable; this keeps tests
    and a storeless sidecar honest with the shipped defaults. The autonomy class
    is never read here: it seeds the store once, at creation.
    """
    return TrackPolicies(
        intake_new=intake or IntakePolicy(),
        intake_repin=RepinPolicy(limits=repin or DEFAULT_REPIN_LIMITS),
    )


def parse_policies(
    document: Mapping[str, Any] | None, defaults: TrackPolicies | None = None
) -> TrackPolicies:
    """One strict parse: a full or partial document over the given defaults.

    Unknown stages and unknown keys are refused with the key named, so a typo in
    any of the three edit surfaces is a 400, never a silently ignored setting.
    """
    base = policy_document(defaults or TrackPolicies())
    document = document or {}
    if not isinstance(document, Mapping):
        raise ValueError("the policy document must be a table of stages")
    unknown = sorted(set(document) - set(STAGES))
    if unknown:
        raise ValueError(f"unknown stage(s): {', '.join(unknown)}")
    merged: dict[str, Mapping[str, Any]] = {}
    for stage in STAGES:
        raw = document.get(stage)
        if raw is None:
            merged[stage] = base[stage]
        elif not isinstance(raw, Mapping):
            raise ValueError(f"{stage} must be a table")
        else:
            merged[stage] = {**base[stage], **raw}
    return TrackPolicies(
        intake_new=IntakePolicy.from_mapping(merged["intake_new"]),
        intake_repin=RepinPolicy.from_mapping(merged["intake_repin"]),
    )


def policy_document(policies: TrackPolicies) -> dict[str, dict[str, Any]]:
    """The pair as the complete document the store persists."""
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
                for key in REPIN_LIMIT_KEYS
            },
        },
    }


def split_legacy_intake(legacy: IntakePolicy, seed: TrackPolicies) -> TrackPolicies:
    """Split the legacy ``[scheduler.intake]`` table across the two stages by kind.

    New kinds land in ``intake_new``; ``repin`` lands in ``intake_repin``. The
    table's ``enabled`` applies only to the stages its kinds selected, so a table
    that never selected re-pin cards cannot switch that stage on.
    """
    new_kinds = tuple(kind for kind in legacy.kinds if kind in DISCOVERY_KINDS)
    intake_new = seed.intake_new
    if new_kinds:
        intake_new = IntakePolicy(
            enabled=legacy.enabled,
            min_interval_s=legacy.min_interval_s,
            per_tick=legacy.per_tick,
            per_day=legacy.per_day,
            max_in_flight=legacy.max_in_flight,
            kinds=new_kinds,
            min_age_s=legacy.min_age_s,
        )
    intake_repin = seed.intake_repin
    if ItemKind.REPIN.value in legacy.kinds:
        intake_repin = RepinPolicy(
            enabled=legacy.enabled,
            min_interval_s=legacy.min_interval_s,
            limits=RepinLimits(
                per_tick=legacy.per_tick,
                per_day=legacy.per_day,
                max_in_flight=legacy.max_in_flight,
                sources={key: "file" for key in REPIN_LIMIT_KEYS},
            ),
        )
    return TrackPolicies(intake_new=intake_new, intake_repin=intake_repin)

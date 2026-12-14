"""Conservative inactivity checks for selected historic local days.

Only hourly statistics survive recorder purges. An absent switch history
cannot prove inactivity. Fuel always requires complete temperature extrema,
and unmetered electric heat needs an explicit, date-bounded confirmation.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

_HOUR = timedelta(hours=1)


def _bounds(row: dict) -> tuple[float, float] | None:
    low, high = row.get("min"), row.get("max")
    if low is None or high is None or not math.isfinite(low) or not math.isfinite(high):
        return None
    return (low, high) if low <= high else None


def _fuel(spec: dict, stats: dict, hours: list[datetime], previous: list[datetime]) -> set[str]:
    reasons = set()
    readings = stats.get(spec["temperature_entity"], {})
    limit, rise = spec["max_temp_c"], spec["max_rise_c"]
    for at in hours:
        bounds = _bounds(readings.get(at, {}))
        if bounds is None or bounds[0] < -50 or bounds[1] > 200:
            reasons.add("temperature_gap")
            continue
        low, high = bounds
        preceding = _bounds(readings.get(at - _HOUR, {}))
        if high >= limit:
            reasons.add("temperature_high")
        if high - min(low, preceding[0] if preceding else low) > rise:
            reasons.add("temperature_rise")
    # Use a new rise or a threshold crossing, not a hot but steadily
    # cooling previous morning, to avoid repeatedly extending the hold.
    for at in previous:
        here = _bounds(readings.get(at, {}))
        before = _bounds(readings.get(at - _HOUR, {}))
        if here and before and (here[1] - before[0] > rise or before[1] < limit <= here[1]):
            reasons.add("fuel_cooldown")
    for entity in spec["activity_entities"]:
        if not entity.startswith("sensor."):
            continue  # switch, binary and tag edges are live-only
        values = stats.get(entity, {})
        for at in hours:
            bounds = _bounds(values.get(at, {}))
            if not bounds or bounds[0] < 0:
                reasons.add("activity_gap")
            elif bounds[1] > 0:
                reasons.add("fuel_activity")
        if any((values.get(at, {}).get("max") or 0) > 0 for at in previous):
            reasons.add("fuel_cooldown")
    return reasons


def _electric(spec: dict, stats: dict, hours: list[datetime]) -> set[str]:
    """Contradictory recorder evidence vetoes an owner's confirmation."""
    reasons = set()
    for unit in spec["radiators"]:
        for at in hours:
            for field in ("power_entity", "usage_entity"):
                row = stats.get(unit[field], {}).get(at, {})
                if any(row.get(k) not in (0, None) for k in ("min", "max")):
                    reasons.add("radiator_activity")
            change = stats.get(unit["energy_entity"], {}).get(at, {}).get("change")
            if change not in (0, None):
                reasons.add("radiator_energy_change")
            room = stats.get(unit["room_entity"], {}).get(at, {}).get("min")
            target = stats.get(unit["target_entity"], {}).get(at, {}).get("max")
            if room is not None and target is not None and not room > target + 1:
                reasons.add("radiator_idle_margin_unproven")
    return reasons


def assess(
    spec: dict, stats: dict, hours: list[datetime], previous: list[datetime], confirmed: set[str]
) -> tuple[dict[str, str], list[str]]:
    """Return proof per source and any vetoes for these UTC hours."""
    proof: dict[str, str] = {}
    vetoes: list[str] = []
    for sid, monitor in spec.items():
        if "radiators" in monitor:
            issues = _electric(monitor, stats, hours)
            if sid not in confirmed:
                issues.add("unconfirmed_electric_source")
            label = "owner_confirmed_idle"
        else:
            issues = _fuel(monitor, stats, hours, previous)
            label = "hourly_idle"
        if issues:
            vetoes.extend(f"{sid}: {issue}" for issue in sorted(issues))
        else:
            proof[sid] = label
    return proof, vetoes

"""Read Home Assistant states and record daily idle evidence without actuation."""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter

from . import idle, temp_source

_THERMAL_FRESHNESS_S = 15 * 60
_HEARTBEAT_FRESHNESS_S = 180
_TARGET_MARGIN_C = 1.0
_FUEL_TEMP_RANGE_C = (-90.0, 200.0)
_COUNTER_TOLERANCE_KWH = 1e-9


def _number(state: State | None) -> float | None:
    if state is None:
        return None
    try:
        value = float(state.state)
    except (ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _temperature(
    state: State | None, limits: tuple[float, float] = temp_source.PLAUSIBLE_TEMP_RANGE_C
) -> float | None:
    if (value := _number(state)) is None:
        return None
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    if unit not in (None, "°C", "C", "°F", "F", "K"):
        return None
    value = temp_source.to_celsius(value, unit)
    return value if limits[0] <= value <= limits[1] else None


def _nonnegative(state: State | None, converter=None, target=None) -> float | None:
    if (value := _number(state)) is None or value < 0:
        return None
    if converter is not None:
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if unit is not None and unit != target:
            try:
                value = converter.convert(value, unit, target)
            except (HomeAssistantError, TypeError):
                return None
    return value if math.isfinite(value) else None


def _relay(state: State | None) -> bool | None:
    if state is None:
        return None
    value = state.state.strip().lower()
    if value in {"on", "true", "1"}:
        return True
    if value in {"off", "false", "0"}:
        return False
    return None


def _activity(state: State | None) -> bool | None:
    if (relay := _relay(state)) is not None:
        return relay
    value = _nonnegative(state)
    return None if value is None else value > 0


def _state_timestamp(state: State | None) -> float | None:
    if state is None:
        return None
    try:
        return idle.timestamp(datetime.fromisoformat(state.state))
    except (ValueError, OverflowError, OSError):
        return None


def _fresh_report(state: State | None, at: float, max_age: float) -> bool:
    return state is not None and 0 <= at - idle.timestamp(state.last_reported) <= max_age


def _valid_heartbeat(state: State | None, at: float) -> bool:
    if not _fresh_report(state, at, _HEARTBEAT_FRESHNESS_S):
        return False
    # A thermostat's clock may drift. Require HA to see it advance, so
    # a cached clock value reported repeatedly cannot mask a disconnect.
    if not 0 <= at - idle.timestamp(state.last_changed) <= _HEARTBEAT_FRESHNESS_S:
        return False
    if ":" not in state.state:
        return False
    try:
        datetime.fromisoformat(state.state)
    except ValueError:
        try:
            datetime.strptime(state.state, "%d.%m.%Y %H:%M")
        except ValueError:
            return False
    return True


def _power(state: State | None) -> float | None:
    return _nonnegative(state, PowerConverter, UnitOfPower.WATT)


def _usage(state: State | None) -> float | None:
    value = _nonnegative(state)
    return value if value is not None and value <= 100 else None


def _signal(
    row: dict, value: bool | float | None, active_reason: str, invalid_reason: str
) -> str | None:
    if value is None:
        return invalid_reason
    if value:
        idle.latch(row, active_reason)
        if active_reason == "fuel_activity":
            row["fuel_used"] = True
    return None


def _fuel_signal(row: dict, entity_id: str, state: State | None, at: float) -> str | None:
    if entity_id.startswith("tag."):
        scan = _state_timestamp(state)
        if scan is None or scan > at:
            return "fuel_activity_unavailable"
        row["last_tag_scan"] = max(scan, row.get("last_tag_scan", scan))
        return None
    return _signal(row, _activity(state), "fuel_activity", "fuel_activity_unavailable")


# Signal readers used identically for sampled states and short activity edges.
_RADIATOR_SIGNALS = {
    "power_entity": (_power, "radiator_power_on", "radiator_power_unavailable"),
    "usage_entity": (_usage, "radiator_usage_on", "radiator_usage_unavailable"),
    "relay_entity": (_relay, "radiator_relay_on", "radiator_relay_unavailable"),
}


class IdleMonitor:
    """Keep the persisted day state small and free of HA state objects."""

    def __init__(self, hass: HomeAssistant, config: dict) -> None:
        self.hass = hass
        self.config = config
        self._fingerprint = idle.fingerprint(config)
        self._watches: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for sid, monitor in config.items():
            if "radiators" in monitor:
                for radiator in monitor["radiators"]:
                    for key in _RADIATOR_SIGNALS:
                        self._watches[radiator[key]].append((sid, key))
            else:
                for entity_id in monitor["activity_entities"]:
                    self._watches[entity_id].append((sid, "activity"))
        self.watched = frozenset(self._watches)

    def _sources(self, state_dict: dict) -> dict:
        if state_dict.get("fingerprint") != self._fingerprint:
            day_start = state_dict.get("day_start")
            state_dict.clear()
            state_dict.update(fingerprint=self._fingerprint, sources={})
            if day_start is not None:
                state_dict["day_start"] = day_start
        return state_dict["sources"]

    def observe_event(self, state_dict: dict, new_state: State | None, now_utc: datetime) -> bool:
        """Latch a brief activity edge and report whether it changed the evidence."""
        if new_state is None or new_state.entity_id not in self._watches:
            return False
        at = idle.timestamp(now_utc)
        sources = self._sources(state_dict)
        changed = False
        for sid, key in self._watches[new_state.entity_id]:
            row = sources.setdefault(sid, {})
            previous = (
                len(row.get("activity", ())),
                row.get("last_tag_scan"),
                row.get("interrupted"),
            )
            if key == "activity":
                issue = _fuel_signal(row, new_state.entity_id, new_state, at)
            else:
                read, active, invalid = _RADIATOR_SIGNALS[key]
                issue = _signal(row, read(new_state), active, invalid)
            if issue:
                row["interrupted"] = True
            current = (
                len(row.get("activity", ())),
                row.get("last_tag_scan"),
                row.get("interrupted"),
            )
            changed |= previous != current
        return changed

    def note_fuel_use(self, state_dict: dict, sid: str) -> None:
        """Record fuel use established by a manual log for the accumulator day."""
        if sid in self.config and "temperature_entity" in self.config[sid]:
            row = self._sources(state_dict).setdefault(sid, {})
            idle.latch(row, "fuel_activity")
            row["fuel_used"] = True

    def _sample_fuel(self, row: dict, monitor: dict, at: float, issues: set[str]) -> None:
        state = self.hass.states.get(monitor["temperature_entity"])
        temperature = _temperature(state, _FUEL_TEMP_RANGE_C)
        if temperature is not None and _fresh_report(state, at, _THERMAL_FRESHNESS_S):
            idle.record_temperature(
                row, at, temperature, monitor["max_temp_c"], monitor["max_rise_c"]
            )
        else:
            issues.add("fuel_temperature_unavailable")
        for entity_id in monitor["activity_entities"]:
            if issue := _fuel_signal(row, entity_id, self.hass.states.get(entity_id), at):
                issues.add(issue)

    def _sample_radiator(self, row: dict, radiator: dict, at: float, issues: set[str]) -> None:
        get = self.hass.states.get
        for key, (read, active, invalid) in _RADIATOR_SIGNALS.items():
            if issue := _signal(row, read(get(radiator[key])), active, invalid):
                issues.add(issue)
        heartbeat_valid = _valid_heartbeat(get(radiator["heartbeat_entity"]), at)
        if not heartbeat_valid:
            issues.add("radiator_heartbeat_unavailable")
        room = _temperature(get(radiator["room_entity"]))
        target = _temperature(get(radiator["target_entity"]))
        if room is None or target is None:
            issues.add("radiator_temperature_unavailable")
        elif heartbeat_valid and room <= target + _TARGET_MARGIN_C:
            idle.latch(row, "radiator_idle_margin_unproven")

        energy_id = radiator["energy_entity"]
        energy = _nonnegative(get(energy_id), EnergyConverter, UnitOfEnergy.KILO_WATT_HOUR)
        if energy is None:
            issues.add("radiator_energy_unavailable")
            return
        counters = row.setdefault("energy", {})
        previous = counters.get(energy_id)
        if previous is not None and not math.isclose(
            previous, energy, rel_tol=0.0, abs_tol=_COUNTER_TOLERANCE_KWH
        ):
            idle.latch(
                row, "radiator_energy_increased" if energy > previous else "radiator_energy_reset"
            )
        counters[energy_id] = energy

    def sample(self, state_dict: dict, now_utc: datetime) -> None:
        """Sample configured sources once per minute (truth comes from their meters)."""
        if not self.config:
            return
        at = idle.timestamp(now_utc)
        sources = self._sources(state_dict)
        for sid, monitor in self.config.items():
            row = sources.setdefault(sid, {})
            issues: set[str] = set()
            if at >= row.get("last_sample", at):
                if "radiators" in monitor:
                    for radiator in monitor["radiators"]:
                        self._sample_radiator(row, radiator, at, issues)
                else:
                    self._sample_fuel(row, monitor, at, issues)
            idle.record_observation(row, at, issues)

    def reasons(
        self, state_dict: dict, day_start_utc: datetime, day_end_utc: datetime
    ) -> dict[str, list[str]]:
        """Report exactly which sources lack enough evidence of daily non-use."""
        if not self.config:
            return {}
        start = idle.timestamp(day_start_utc)
        end = idle.timestamp(day_end_utc)
        sources = self._sources(state_dict)
        state_dict["day_start"] = start
        return {sid: idle.reasons(sources.get(sid, {}), start, end) for sid in self.config}

    def next_day(self, state_dict: dict, day_start_utc: datetime) -> dict:
        """Carry baseline readings and at most one day of fuel cooldown."""
        if not self.config:
            return {}
        start = idle.timestamp(day_start_utc)
        sources = self._sources(state_dict)
        previous_start = state_dict.get("day_start")
        rolled = {
            sid: idle.roll_source(
                row,
                previous_start if previous_start is not None else row.get("first_valid", start),
                start,
            )
            for sid, row in sources.items()
        }
        return {"fingerprint": self._fingerprint, "day_start": start, "sources": rolled}

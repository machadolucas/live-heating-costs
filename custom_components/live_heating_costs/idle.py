"""Configuration and UTC evidence for days with no observed unmetered heat."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime

_ENTITY_ID = re.compile(r"[a-z][a-z0-9_]*\.[a-z0-9_]+")
_FUEL_FIELDS = {"temperature_entity", "max_temp_c", "max_rise_c", "activity_entities"}
_RADIATOR_FIELDS = {
    "power_entity",
    "usage_entity",
    "energy_entity",
    "relay_entity",
    "room_entity",
    "target_entity",
    "heartbeat_entity",
}
_METER_FIELDS = {"power_entity", "usage_entity", "energy_entity", "relay_entity"}

# One minute between samples, with room for event-loop jitter. A missed tick
# starts a blind interval, even when both endpoint readings are valid.
_MAX_SAMPLE_INTERVAL_S = 90
_MAX_BLIND_INTERVAL_S = 15 * 60
_MIN_COVERAGE = 0.9
_RISE_WINDOW_S = 60 * 60


def _entity_id(value: object, key: str) -> str:
    if not isinstance(value, str) or not _ENTITY_ID.fullmatch(value):
        raise ValueError(f"{key} must be an entity ID")
    return value


def _finite_number(value: object, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be a finite number")
    try:
        if math.isfinite(value):
            return float(value)
    except OverflowError:
        pass
    raise ValueError(f"{key} must be a finite number")


def validate_config(raw: object) -> dict:
    """Normalize each configured source to a fuel or radiator monitor."""
    if not isinstance(raw, dict):
        raise ValueError("Idle monitoring must map source IDs to monitors")
    config = {}
    meter_ids: set[str] = set()
    temperature_ids: set[str] = set()
    for sid, monitor in raw.items():
        if not isinstance(sid, str) or not sid.strip():
            raise ValueError("Idle monitoring needs nonempty source IDs")
        if not isinstance(monitor, dict) or not monitor:
            raise ValueError(f"Source {sid} needs a nonempty idle monitor")
        if "radiators" in monitor:
            if set(monitor) != {"radiators"}:
                raise ValueError(f"Source {sid} has unknown radiator monitor fields")
            radiators = monitor["radiators"]
            if not isinstance(radiators, list) or not radiators:
                raise ValueError(f"Source {sid} needs at least one radiator")
            normalized = []
            for radiator in radiators:
                if not isinstance(radiator, dict) or set(radiator) != _RADIATOR_FIELDS:
                    raise ValueError(f"Source {sid} has missing or unknown radiator fields")
                fields = {key: _entity_id(value, key) for key, value in radiator.items()}
                meters = {fields[key] for key in _METER_FIELDS}
                if len(set(fields.values())) != len(fields) or meters & meter_ids:
                    raise ValueError(f"Source {sid} has duplicate radiator entity assignments")
                meter_ids.update(meters)
                normalized.append(fields)
            config[sid] = {"radiators": normalized}
            continue
        if set(monitor) - _FUEL_FIELDS:
            raise ValueError(f"Source {sid} has unknown fuel monitor fields")
        temperature = _entity_id(monitor.get("temperature_entity"), "temperature_entity")
        if temperature in temperature_ids:
            raise ValueError("Each fuel source needs its own temperature sensor")
        temperature_ids.add(temperature)
        max_temp = _finite_number(monitor.get("max_temp_c"), "max_temp_c")
        max_rise = _finite_number(monitor.get("max_rise_c"), "max_rise_c")
        if max_rise <= 0:
            raise ValueError("max_rise_c must be positive")
        activity = monitor.get("activity_entities", [])
        if not isinstance(activity, list):
            raise ValueError("activity_entities must be a list of entity IDs")
        activity_ids = [_entity_id(value, "activity_entities") for value in activity]
        if temperature in activity_ids or len(set(activity_ids)) != len(activity_ids):
            raise ValueError(f"Source {sid} has duplicate fuel entity assignments")
        config[sid] = {
            "temperature_entity": temperature,
            "max_temp_c": max_temp,
            "max_rise_c": max_rise,
            "activity_entities": activity_ids,
        }
    return config


def fingerprint(config: dict) -> str:
    """Invalidates evidence when the configured checks change."""
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def timestamp(when: datetime) -> float:
    if when.utcoffset() is None:
        raise ValueError("Idle monitoring requires a timezone-aware timestamp")
    return when.timestamp()


def latch(row: dict, reason: str) -> None:
    reasons = row.setdefault("activity", [])
    if reason not in reasons:
        reasons.append(reason)


def record_temperature(row: dict, at: float, temp: float, limit: float, rise: float) -> None:
    # Keep only candidate minima for the rolling comparison, including the
    # previous evening when it was observed within the one-hour window.
    minima = row.setdefault("temperature_minima", [])
    while minima and minima[0][0] < at - _RISE_WINDOW_S:
        minima.pop(0)
    hot = temp >= limit
    rising = bool(minima and temp - minima[0][1] > rise)
    if hot:
        latch(row, "fuel_temperature_high")
        if not row.get("temperature_high"):
            row["fuel_used"] = True
    if rising:
        latch(row, "fuel_temperature_rise")
        if not row.get("temperature_rising"):
            row["fuel_used"] = True
    row["temperature_high"] = hot
    row["temperature_rising"] = rising
    while minima and minima[-1][1] >= temp:
        minima.pop()
    minima.append([at, temp])


def record_observation(row: dict, at: float, issues: set[str]) -> None:
    previous_sample = row.get("last_sample")
    if previous_sample is not None and at < previous_sample:
        latch(row, "clock_reversed")
        row["interrupted"] = True
        return
    row["last_sample"] = at
    row["sample_issues"] = sorted(issues)
    if issues:
        row["interrupted"] = True
        return
    row.setdefault("first_valid", at)
    if (previous_valid := row.get("last_valid")) is not None:
        elapsed = at - previous_valid
        if not row.get("interrupted") and elapsed <= _MAX_SAMPLE_INTERVAL_S:
            row["covered_s"] = row.get("covered_s", 0) + elapsed
        else:
            row["max_gap_s"] = max(elapsed, row.get("max_gap_s", 0))
    row["last_valid"] = at
    row["interrupted"] = False


def reasons(row: dict, start: float, end: float) -> list[str]:
    result = set(row.get("activity", ()))
    if row.get("fuel_cooldown"):
        result.add("fuel_cooldown")
    if start <= row.get("last_tag_scan", -math.inf) < end:
        result.add("fuel_activity")
    if end <= start or row.get("covered_s", 0) < _MIN_COVERAGE * (end - start):
        result.add("insufficient_coverage")
    first = row.get("first_valid", end)
    last = row.get("last_valid", start)
    if max(first - start, end - last, row.get("max_gap_s", 0)) > _MAX_BLIND_INTERVAL_S:
        result.add("observation_gap")
    if first < start or last > end:
        result.add("observation_outside_day")
    if result & {"insufficient_coverage", "observation_gap", "observation_outside_day"}:
        result.update(row.get("sample_issues", ()))
    return sorted(result)


def roll_source(row: dict, previous_start: float, start: float) -> dict:
    rolled = {}
    if start - previous_start <= 26 * 3600 and (
        row.get("fuel_used") or previous_start <= row.get("last_tag_scan", -math.inf) < start
    ):
        rolled["fuel_cooldown"] = True
    if "temperature_high" in row:
        rolled["temperature_high"] = row["temperature_high"]
    if "temperature_rising" in row:
        rolled["temperature_rising"] = row["temperature_rising"]
    if minima := [
        point
        for point in row.get("temperature_minima", ())
        if start - _RISE_WINDOW_S <= point[0] < start
    ]:
        rolled["temperature_minima"] = minima
    if "energy" in row:
        rolled["energy"] = row["energy"].copy()
    return rolled

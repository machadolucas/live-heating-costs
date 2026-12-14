"""Pure idle evidence keeps the real day length and observation gaps explicit."""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import _pure_imports  # noqa: F401 -- registers the isolated pure-module namespace
import pytest

# isort: split

from _live_heating_costs_unit import idle

_FUEL = {"temperature_entity": "sensor.test_probe", "max_temp_c": 30, "max_rise_c": 4}
_RADIATOR = {
    f"{key}_entity": f"sensor.test_{key}"
    for key in ("room", "target", "relay", "energy", "power", "usage", "heartbeat")
}


def test_configuration_normalizes_only_valid_nonempty_source_monitors():
    assert idle.validate_config({}) == {}
    result = idle.validate_config({"f": _FUEL, "e": {"radiators": [_RADIATOR]}})
    assert result["f"] == {**_FUEL, "activity_entities": []}
    assert result["e"]["radiators"][0] == _RADIATOR
    assert result["e"]["radiators"][0] is not _RADIATOR
    assert idle.fingerprint(result) == idle.fingerprint(dict(reversed(result.items())))


@pytest.mark.parametrize(
    "config",
    [
        [],
        {"f": {}},
        {"f": _FUEL, "g": _FUEL},
        {" ": _FUEL},
        {"f": {**_FUEL, "unused": 1}},
        {"f": {**_FUEL, "max_rise_c": 0}},
        {"f": {**_FUEL, "max_temp_c": float("inf")}},
        {"f": {**_FUEL, "max_temp_c": True}},
        {"f": {**_FUEL, "temperature_entity": "sensor.invalid name"}},
        {"f": {**_FUEL, "activity_entities": "switch.invalid_type"}},
        {"a": {"radiators": []}},
        {"a": {"radiators": [dict(_RADIATOR, extra=1)]}},
        {"a": {"radiators": [_RADIATOR]}, "b": {"radiators": [_RADIATOR]}},
    ],
)
def test_reject_invalid_configuration(config):
    with pytest.raises(ValueError):
        idle.validate_config(config)


@pytest.mark.parametrize(("month", "day", "length"), [(3, 29, 23), (10, 25, 25)])
def test_dst_day_with_short_outage_survives_json_restart(month, day, length):
    zone = ZoneInfo("Europe/Paris")
    start = int(idle.timestamp(datetime(2026, month, day, tzinfo=zone)))
    end = int(idle.timestamp(datetime(2026, month, day + 1, tzinfo=zone)))
    assert end - start == length * 3600
    row = {}
    for at in range(start, start + 3600, 60):
        idle.record_observation(row, at, set())
    row = json.loads(json.dumps(row))
    for at in range(start + 3900, end, 60):
        idle.record_observation(row, at, set())
    assert row["covered_s"] == end - start - 420
    assert idle.reasons(row, start, end) == []


@pytest.mark.parametrize("position", ["start", "middle", "end"])
def test_coverage_alone_does_not_make_long_blind_intervals_acceptable(position):
    end = 24 * 3600
    row = {}
    starts = {"start": 0, "middle": 60 * 60, "end": end - 16 * 60}
    gap = range(starts[position], starts[position] + 16 * 60, 60)
    for at in range(0, end, 60):
        if at not in gap:
            idle.record_observation(row, at, set())
    assert idle.reasons(row, 0, end) == ["observation_gap"]


def test_many_short_blind_intervals_can_fail_total_coverage():
    end = 24 * 3600
    row = {}
    for at in range(0, end, 60):
        if at % 3600 < 3000:
            idle.record_observation(row, at, set())
    assert idle.reasons(row, 0, end) == ["insufficient_coverage"]


def test_reversed_clock_cannot_add_coverage():
    row = {}
    for at in (0, 60, 120, 60, 120, 180):
        idle.record_observation(row, at, set())
    assert row["covered_s"] == 180
    assert "clock_reversed" in idle.reasons(row, 0, 240)


def test_rising_temperature_and_hysteresis_survive_day_roll():
    row = {}
    for at, temp in [(86040, 20), (86100, 25), (86160, 40)]:
        idle.record_temperature(row, at, temp, 30, 4)
    assert set(row["activity"]) == {"fuel_temperature_high", "fuel_temperature_rise"}
    row = idle.roll_source(row, 0, 86400)
    assert row["fuel_cooldown"]
    idle.record_temperature(row, 86460, 39, 30, 4)
    assert "fuel_used" not in row
    assert not idle.roll_source(row, 86400, 172800).get("fuel_cooldown")

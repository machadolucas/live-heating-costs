"""Home Assistant state reads and activity edges for the daily idle proof."""

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant, State

from custom_components.live_heating_costs.idle import validate_config
from custom_components.live_heating_costs.idle_monitor import IdleMonitor

_START = datetime(2026, 1, 15, tzinfo=UTC)
_MINUTE = timedelta(minutes=1)
_DAY = timedelta(days=1)
_END = _START + _DAY
_FUEL = {
    "temperature_entity": "sensor.test_fuel_temperature",
    "max_temp_c": 30,
    "max_rise_c": 4,
    "activity_entities": ["tag.test_fuel", "sensor.test_fuel_minutes", "switch.test_fuel"],
}
_RADIATOR = {
    f"{key}_entity": f"sensor.test_radiator_{key}"
    for key in ("room", "target", "relay", "energy", "power", "usage", "heartbeat")
}


def _set(hass, entity_id, state, at, unit=None):
    attrs = {"unit_of_measurement": unit} if unit else None
    hass.states.async_set(entity_id, state, attrs, timestamp=at.timestamp())


def _set_fuel(hass, temperature=68, at=_START):
    _set(hass, _FUEL["temperature_entity"], str(temperature), at, "°F")
    _set(hass, "tag.test_fuel", (_START - 2 * _DAY).isoformat(), at)
    _set(hass, "sensor.test_fuel_minutes", "0", at)
    _set(hass, "switch.test_fuel", "off", at)


def _set_radiator(hass):
    _set(hass, _RADIATOR["power_entity"], "0", _START, "kW")
    _set(hass, _RADIATOR["usage_entity"], "0", _START, "%")
    _set(hass, _RADIATOR["energy_entity"], "500", _START, "Wh")
    _set(hass, _RADIATOR["relay_entity"], "False", _START)
    _set(hass, _RADIATOR["room_entity"], "22", _START, "°C")
    _set(hass, _RADIATOR["target_entity"], "293.15", _START, "K")


def _run_day(hass, monitor, state, update):
    for minute in range(1440):
        at = _START + minute * _MINUTE
        update(hass, at)
        monitor.sample(state, at)


async def test_quiet_fuel_and_electric_day(hass: HomeAssistant):
    monitor = IdleMonitor(
        hass, validate_config({"fuel": _FUEL, "electric": {"radiators": [_RADIATOR]}})
    )
    state = {}
    _set_radiator(hass)
    for minute in range(1440):
        at = _START + minute * _MINUTE
        _set_fuel(hass, at=at)
        # Device wall time is different from HA's observation time.
        clock = (at + timedelta(minutes=7)).strftime("%d.%m.%Y %H:%M")
        _set(hass, _RADIATOR["heartbeat_entity"], clock, at)
        monitor.sample(state, at)
    assert monitor.watched == {
        *_FUEL["activity_entities"],
        _RADIATOR["power_entity"],
        _RADIATOR["usage_entity"],
        _RADIATOR["relay_entity"],
    }
    assert monitor.reasons(state, _START, _END) == {"fuel": [], "electric": []}


async def test_short_activity_edges_and_manual_log_latch_for_current_day(hass: HomeAssistant):
    monitor = IdleMonitor(
        hass, validate_config({"fuel": _FUEL, "electric": {"radiators": [_RADIATOR]}})
    )
    state = {}
    _set_radiator(hass)
    _set_fuel(hass)
    monitor.sample(state, _START)
    event_time = _START + timedelta(seconds=15)
    for entity_id, active, inactive in (
        ("sensor.test_fuel_minutes", "0.5", "0"),
        (_RADIATOR["power_entity"], "0.2", "0"),
        (_RADIATOR["relay_entity"], "True", "False"),
        (_RADIATOR["usage_entity"], "10", "0"),
    ):
        assert monitor.observe_event(state, State(entity_id, active), event_time)
        assert not monitor.observe_event(state, State(entity_id, inactive), event_time)
    reasons = monitor.reasons(state, _START, _END)
    assert "fuel_activity" in reasons["fuel"]
    assert {"radiator_relay_on", "radiator_power_on", "radiator_usage_on"} <= set(
        reasons["electric"]
    )
    next_day = monitor.next_day(state, _END)
    assert "fuel_cooldown" in monitor.reasons(next_day, _END, _END + _DAY)["fuel"]
    monitor.note_fuel_use(next_day, "fuel")
    assert "fuel_activity" in monitor.reasons(next_day, _END, _END + _DAY)["fuel"]
    assert (
        "fuel_cooldown"
        in monitor.reasons(monitor.next_day(next_day, _END + _DAY), _END + _DAY, _END + 2 * _DAY)[
            "fuel"
        ]
    )


async def test_detects_new_nfc_scan_without_arming_on_stale_tag(hass: HomeAssistant):
    monitor = IdleMonitor(hass, validate_config({"fuel": _FUEL}))
    state = {}
    _run_day(hass, monitor, state, lambda hass, at: _set_fuel(hass, at=at))
    assert monitor.reasons(state, _START, _END)["fuel"] == []
    at = _START + timedelta(hours=12)
    monitor.observe_event(state, State("tag.test_fuel", at.isoformat()), at)
    assert monitor.reasons(state, _START, _END)["fuel"] == ["fuel_activity"]
    state = monitor.next_day(state, _END)
    assert "fuel_cooldown" in monitor.reasons(state, _END, _END + _DAY)["fuel"]
    state = monitor.next_day(state, _END + _DAY)
    assert "fuel_cooldown" not in monitor.reasons(state, _END + _DAY, _END + 2 * _DAY)["fuel"]


@pytest.mark.parametrize(
    "mode", ["stale", "cached", "invalid", "unsafe_margin", "energy_increase", "energy_reset"]
)
async def test_radiator_checks_cover_staleness_margin_and_energy(hass: HomeAssistant, mode):
    monitor = IdleMonitor(hass, validate_config({"electric": {"radiators": [_RADIATOR]}}))
    state = {}
    _set_radiator(hass)
    _set(hass, _RADIATOR["heartbeat_entity"], _START.isoformat(), _START)
    monitor.sample(state, _START)
    at = _START + 4 * _MINUTE
    if mode in {"stale", "cached"}:
        if mode == "cached":
            _set(hass, _RADIATOR["heartbeat_entity"], _START.isoformat(), at)
        expected = "radiator_heartbeat_unavailable"
    else:
        _set(hass, _RADIATOR["heartbeat_entity"], at.isoformat(), at)
        if mode == "invalid":
            _set(hass, _RADIATOR["heartbeat_entity"], "bogus", at)
            expected = "radiator_heartbeat_unavailable"
        elif mode == "unsafe_margin":
            _set(hass, _RADIATOR["room_entity"], "21", at, "°C")
            expected = "radiator_idle_margin_unproven"
        elif mode == "energy_increase":
            _set(hass, _RADIATOR["energy_entity"], "0.501", at, "kWh")
            expected = "radiator_energy_increased"
        else:
            _set(hass, _RADIATOR["energy_entity"], "0", at, "kWh")
            expected = "radiator_energy_reset"
    monitor.sample(state, at)
    assert expected in monitor.reasons(state, _START, _END)["electric"]


async def test_fuel_rejects_stale_or_implausible_and_detects_sauna_temperature(hass: HomeAssistant):
    monitor = IdleMonitor(hass, validate_config({"fuel": _FUEL}))
    state = {}
    _set_fuel(hass, temperature=230)
    monitor.sample(state, _START)
    assert "fuel_temperature_high" in monitor.reasons(state, _START, _END)["fuel"]
    at = _START + timedelta(minutes=16)
    monitor.sample(state, at)
    assert "fuel_temperature_unavailable" in monitor.reasons(state, _START, _END)["fuel"]
    _set_fuel(hass, temperature=-999, at=at)
    monitor.sample(state, at)
    assert "fuel_temperature_unavailable" in monitor.reasons(state, _START, _END)["fuel"]


async def test_config_change_rebaselines_collected_evidence(hass: HomeAssistant):
    monitor = IdleMonitor(hass, validate_config({"fuel": _FUEL}))
    state = {}
    _run_day(hass, monitor, state, lambda hass, at: _set_fuel(hass, at=at))
    assert monitor.reasons(state, _START, _END)["fuel"] == []
    monitor = IdleMonitor(hass, validate_config({"fuel": {**_FUEL, "max_temp_c": 29}}))
    assert monitor.reasons(state, _START, _END)["fuel"] == [
        "insufficient_coverage",
        "observation_gap",
    ]

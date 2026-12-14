"""Regression cases for advisory outputs at HA state and time boundaries."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
from conftest import async_setup_hub, curve_subentry, wood_subentry
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.live_heating_costs import LOG_WOOD_SCHEMA
from custom_components.live_heating_costs.const import DOMAIN


def _pump(**kwargs):
    source = curve_subentry(
        title="Pump",
        preset="msz_fd25va",
        power_entity="sensor.power",
        energy_entity="sensor.energy",
        **kwargs,
    )
    source["subentry_id"] = "pump"
    return source


async def _settle(hass, freezer):
    await hass.async_block_till_done()
    freezer.tick(3)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def test_heating_does_not_depend_on_cost_or_recent_fraction(hass, freezer):
    hass.states.async_set("climate.pump", "heat", {"hvac_action": "heating"})
    hass.states.async_set("sensor.power", "10", {"unit_of_measurement": "W"})
    entry = await async_setup_hub(hass, [_pump(climate_entity="climate.pump")])
    co = entry.runtime_data
    eid = er.async_get(hass).async_get_entity_id("binary_sensor", DOMAIN, "pump_heating")
    assert hass.states.get(eid).state == "off"
    hass.states.async_set("sensor.power", "550", {"unit_of_measurement": "W"})
    await _settle(hass, freezer)
    assert hass.states.get(eid).state == "on"
    assert not co.data.snapshots["pump"].available
    hass.states.async_set("sensor.power", "600", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.energy", "10.25", {"unit_of_measurement": "kWh"})
    await hass.async_block_till_done()
    assert co._debounce_unsub is None
    hass.states.async_set("climate.pump", "heat", {"hvac_action": "defrosting"})
    await _settle(hass, freezer)
    assert hass.states.get(eid).state == "off"
    hass.states.async_set("climate.pump", "unavailable")
    hass.states.async_set("sensor.power", "unavailable")
    await _settle(hass, freezer)
    assert hass.states.get(eid).state == "unknown"


async def test_external_watts_and_pump_temperature_drive_live_refresh(hass, freezer):
    entry = await async_setup_hub(
        hass,
        [_pump(pump_temp_entity="sensor.pump_temp")],
        demand_mode="external_entity",
        demand_unit="kw",
        demand_entity="sensor.demand",
    )
    co = entry.runtime_data
    hass.states.async_set("sensor.demand", "1500", {"unit_of_measurement": "W"})
    await _settle(hass, freezer)
    assert co.data.demand_kw == pytest.approx(1.5)
    assert co.data.snapshots["pump"].cop is None
    hass.states.async_set("sensor.pump_temp", "2", {"unit_of_measurement": "°C"})
    await _settle(hass, freezer)
    assert co.data.snapshots["pump"].cop > 1
    hass.states.async_set("sensor.demand", "-500", {"unit_of_measurement": "W"})
    await _settle(hass, freezer)
    assert co.data.demand_kw is None


async def test_pump_only_grid_survives_weather_outage(hass, freezer):
    now = datetime(2026, 1, 1, 22, tzinfo=UTC)
    freezer.move_to(now)

    def slot(i):
        start = now + timedelta(minutes=15 * i)
        return {
            "start": start.isoformat(),
            "end": (start + timedelta(minutes=15)).isoformat(),
            "buy": 0.2,
        }

    hass.states.async_set(
        "sensor.prices",
        "0.2",
        {"data_yesterday": [slot(i) for i in range(4)], "data_today": [slot(4)]},
    )
    entry = await async_setup_hub(hass, [_pump()], day_ahead_entity="sensor.prices")
    slots = entry.runtime_data.forecast_combined
    assert len(slots) == 5
    assert all(s["partial"] and s["cheapest"] is None for s in slots)


async def test_weather_rejects_bad_rows_and_expired_cache(hass, freezer):
    now = dt_util.utcnow()
    rows = [{"datetime": "bad"}, None, {"datetime": now.isoformat(), "temperature": 3}]

    async def weather(call):
        return {"weather.home": {"forecast": rows}}

    hass.services.async_register(
        "weather", "get_forecasts", weather, supports_response=SupportsResponse.ONLY
    )
    hass.states.async_set("weather.home", "sunny", {"temperature_unit": "°C"})
    entry = await async_setup_hub(hass, [_pump()], weather_entity="weather.home")
    co = entry.runtime_data
    assert [p.temp_c for p in await co._async_weather_temps()] == [3]
    rows.clear()
    assert len(await co._async_weather_temps()) == 1
    freezer.tick(31 * 60)
    assert await co._async_weather_temps() == []


async def test_burn_restore_midnight_and_shared_activity(hass, freezer):
    freezer.move_to(datetime(2026, 1, 1, 12, tzinfo=UTC))
    sources = [wood_subentry(), wood_subentry(title="Fire", mode="event", energy_per_event_kwh=3)]
    entry = await async_setup_hub(hass, sources)
    co = entry.runtime_data
    for value in ("on", "unavailable", "on", "off"):
        hass.states.async_set("switch.wood_stove", value)
        await hass.async_block_till_done()
    assert not co.wood_log
    yesterday = co.day_accum.date
    freezer.tick(timedelta(days=1))
    hass.states.async_set("switch.wood_stove", "on")
    await hass.async_block_till_done()
    assert co.day_accum.date != yesterday
    assert co.day_accum.delivered_kwh == 3
    assert len(co.wood_log) == 1
    await hass.services.async_call(
        DOMAIN, "log_wood", {"energy_kwh": 2, "source": "Fire"}, blocking=True
    )
    assert co.day_accum.wood_kwh == 5


@pytest.mark.parametrize("value", [None, True, 0, -1, "inf", "nan"])
def test_invalid_wood_energy(value):
    with pytest.raises(vol.Invalid):
        LOG_WOOD_SCHEMA({"energy_kwh": value})


async def test_manual_burn_requires_unambiguous_source(hass):
    for name in ("North", "South"):
        await async_setup_hub(hass, [wood_subentry()], name=name)
    for data in ({}, {"source": "Wood stove"}):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN, "log_wood", {"energy_kwh": 1, **data}, blocking=True
            )


async def test_frontend_fallback_is_versioned_and_registered_once(hass):
    from custom_components.live_heating_costs import _async_register_frontend

    with (
        patch.object(hass, "http", create=True) as http,
        patch(
            "custom_components.live_heating_costs._async_register_resource",
            side_effect=RuntimeError("test"),
        ),
        patch("homeassistant.components.frontend.add_extra_js_url") as fallback,
    ):
        http.async_register_static_paths = AsyncMock()
        await _async_register_frontend(hass)
        await _async_register_frontend(hass)
        http.async_register_static_paths.assert_awaited_once()
        fallback.assert_called_once()
        assert "live-heating-costs-card.js?v=" in fallback.call_args.args[-1]

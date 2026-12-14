"""The live UA gate and the bounded, repeat-safe recorder replay."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from conftest import async_setup_hub, resistive_subentry, wood_subentry
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.live_heating_costs import history, idle_history, recovery, ua_learner
from custom_components.live_heating_costs.const import DOMAIN
from custom_components.live_heating_costs.coordinator import DayAccum

FUEL = {
    "temperature_entity": "sensor.stove_temp",
    "max_temp_c": 32,
    "max_rise_c": 4,
    "activity_entities": ["switch.wood_stove", "sensor.burn_minutes"],
}
UNIT = {
    f"{key}_entity": f"sensor.heater_{key}"
    for key in ("room", "target", "relay", "energy", "power", "usage", "heartbeat")
}


async def _hub(hass, *, radiators=False):
    hass.states.async_set("sensor.buy_price", "0.12")
    hass.states.async_set("sensor.outdoor_temp", "8")
    hass.states.async_set("sensor.stove_temp", "21")
    hass.states.async_set("switch.wood_stove", "off")
    hass.states.async_set("sensor.burn_minutes", "0")
    subs = [wood_subentry(), resistive_subentry(energy_entity="sensor.floor")]
    if radiators:
        subs.append(resistive_subentry(title="Emergency heat"))
    shadow = {"indoor": [{"entity_id": "sensor.room"}]}
    entry = await async_setup_hub(hass, subs, backfill_days=0, shadow_model=shadow)
    signature = entry.runtime_data.shadow.signature
    ids = list(entry.subentries)
    spec = {ids[0]: FUEL}
    if radiators:
        spec[ids[2]] = {"radiators": [UNIT]}
    step = await entry.start_reconfigure_flow(hass)
    form = hass.config_entries.flow.async_configure
    step = await form(
        step["flow_id"],
        {
            "name": "Heating",
            "outdoor_temp_entity": "sensor.outdoor_temp",
            "buy_price_entity": "sensor.buy_price",
            "demand_mode": "internal_model",
        },
    )
    for bad in (
        {"broken": FUEL},
        {ids[1]: FUEL},
        {ids[0]: {}},
        {ids[0]: {**FUEL, "activity_entities": []}},
    ):
        step = await form(step["flow_id"], {"backfill_days": 0, "idle_evidence": bad})
        assert step["errors"] == {"idle_evidence": "invalid_idle_evidence"}
    result = await form(
        step["flow_id"],
        {
            "idle_evidence": spec,
            "backfill_days": 0,
            "shadow_model": shadow,
        },
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.runtime_data.idle_monitor.config == spec
    assert entry.runtime_data.shadow.signature == signature
    return entry, ids


def _prepare(co, floor, start):
    acc = co.day_accum
    acc.degree_hours = 230
    acc.delivered_kwh = acc.electricity_kwh = 36
    acc.temp_covered_s = acc.heat_covered_s[floor] = 86400
    for minute in range(1440):
        at = start + timedelta(minutes=minute)
        co.hass.states.async_set("sensor.stove_temp", "21", timestamp=at.timestamp())
        co.idle_monitor.sample(acc.idle_evidence, at)
    return acc


async def test_rollover_confirms_idle_and_latches_short_edges(hass, freezer):
    day = date(2026, 1, 10)
    start = recovery._midnight(day)
    freezer.move_to(start)
    entry, (stove, floor) = await _hub(hass)
    co = entry.runtime_data
    acc = _prepare(co, floor, start)
    detached = DayAccum.from_dict(acc.to_dict())
    assert co.idle_reasons(detached) == {stove: []}
    freezer.move_to(start + timedelta(days=1, seconds=2))
    hass.states.async_set("switch.wood_stove", "on")
    hass.states.async_set("switch.wood_stove", "off")
    await hass.async_block_till_done()
    assert co.ua_state.sample_count == 1
    assert co.ua_state.rows[-1].idle_evidence == ("Wood stove: confirmed_idle",)
    assert co.day_accum.date == "2026-01-11"
    assert "fuel_activity" in co.idle_reasons(co.day_accum)[stove]
    assert co.idle_reasons(detached)[stove] == []
    await hass.config_entries.async_reload(entry.entry_id)
    co = entry.runtime_data
    assert "fuel_activity" in co.idle_reasons(co.day_accum)[stove]
    day2 = _prepare(co, floor, start + timedelta(days=1))
    day2.heat_covered_s[stove] = 86400
    co._maybe_roll_day(day + timedelta(days=2))
    assert co.ua_state.sample_count == 1
    assert "Wood stove" in co.ua_state.rows[-1].incomplete_sources
    assert "fuel_cooldown" in co.idle_reasons(co.day_accum)[stove]


async def test_logged_heat_and_meter_gaps_still_veto(hass, freezer):
    day = date(2026, 1, 10)
    start = recovery._midnight(day)
    freezer.move_to(start)
    entry, (stove, floor) = await _hub(hass)
    co = entry.runtime_data
    acc = _prepare(co, floor, start)
    acc.heat_covered_s[floor] = 10
    co._capture_day(acc)
    assert co.ua_state.rows[-1].incomplete_sources == ("Resistive",)
    acc.heat_covered_s[floor] = 86400
    co.log_wood(stove, 10, "service")
    co._maybe_roll_day(day + timedelta(days=1))
    assert co.ua_state.sample_count == 0
    assert "heat_logged" in co.ua_state.rows[-1].idle_evidence[0]
    assert "fuel_cooldown" in co.idle_reasons(co.day_accum)[stove]


@pytest.fixture
async def staged(hass, monkeypatch, freezer):
    freezer.move_to(recovery._midnight(date(2026, 1, 15)))
    entry, (stove, floor, electric) = await _hub(hass, radiators=True)
    co = entry.runtime_data
    days = [date(2026, 1, d) for d in (11, 12)]
    rows = [
        ua_learner.make_row(day.isoformat(), 100, 25, 25, 0, incomplete_sources=("Emergency heat",))
        for day in days
    ]
    co.ua_state = ua_learner.UaState(
        seed=0.14,
        learned=0.2,
        sample_count=31,
        last_quality_date="2026-01-10",
        rolling_mae_kwh=8,
        rows=tuple(rows),
    )
    hours = [at for day in days for at in recovery._hours(day)]
    stored = {
        entity: [{"start": at.timestamp(), **values} for at in hours]
        for entity, values in {
            "sensor.outdoor_temp": {"mean": 7},
            "sensor.stove_temp": {"min": 19, "max": 21},
            "sensor.burn_minutes": {"min": 0, "max": 0},
            "sensor.floor": {"change": 1.5},
        }.items()
    }

    def stats(hass, start, end, ids, period, units, types):
        assert period == "hour"
        return {key: stored.get(key, []) for key in ids}

    class Recorder:
        async def async_add_executor_job(self, function, *args):
            return function(*args)

    monkeypatch.setattr(history, "statistics_during_period", stats)
    monkeypatch.setattr(history, "get_instance", lambda _: Recorder())

    async def call(**kw):
        data = {
            "entry_id": entry.entry_id,
            "dates": [r.date for r in rows[::-1]],
            "confirmed_idle_sources": [electric],
            **kw,
        }
        return await hass.services.async_call(
            DOMAIN, "recover_days", data, blocking=True, return_response=True
        )

    return entry, call, stored


async def test_preview_stale_token_commit_reload_and_repeat(hass, staged):
    entry, call, data = staged
    co = entry.runtime_data
    before = co.ua_state
    preview = await call()
    assert co.ua_state is before
    assert preview["dates"] == ["2026-01-11", "2026-01-12"]
    assert preview["sample_count"] == 33 and not preview["applied"]
    with pytest.raises(ServiceValidationError, match="token"):
        await call(apply=True)
    data["sensor.floor"][2]["change"] = 1.75
    with pytest.raises(ServiceValidationError, match="token"):
        await call(apply=True, preview_token=preview["preview_token"])
    assert co.ua_state is before
    data["sensor.floor"][2]["change"] = 1.5
    response = await call(apply=True, preview_token=preview["preview_token"])
    assert response["applied"]
    assert co.ua_state.learned == pytest.approx(0.195125)
    assert co.ua_state.rolling_mae_kwh == 8
    assert co.ua_state.last_quality_date == preview["last"]
    assert co.last_recovery["previous"] == before.to_dict()
    assert all(r.quality and r.backfilled for r in co.ua_state.rows)
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.runtime_data.ua_state == co.ua_state
    assert entry.runtime_data.last_recovery == co.last_recovery
    assert (await call(apply=True, preview_token=preview["preview_token"]))["count"] == 0
    assert entry.runtime_data.ua_state.sample_count == 33


async def test_no_partial_updates_and_no_override_for_activity(staged):
    entry, call, stored = staged
    co = entry.runtime_data
    before = co.ua_state
    assert (await call(confirmed_idle_sources=[]))["status"] == "rejected"
    for kw in (
        {"confirmed_idle_sources": [next(iter(entry.subentries))]},
        {"dates": ["no"]},
        {"dates": ["2026-01-11"] * 2},
        {"dates": ["2025-01-12"]},
        {"dates": [dt_util.now().date().isoformat()]},
        {"entry_id": "invalid"},
    ):
        with pytest.raises(ServiceValidationError):
            await call(**kw)
    stored[UNIT["power_entity"]] = [{"start": stored["sensor.floor"][10]["start"], "max": 1}]
    preview = await call()
    assert list(preview["rejected"]) == ["2026-01-11"]
    with pytest.raises(ServiceValidationError, match="rejected"):
        await call(apply=True)
    stored.pop(UNIT["power_entity"])
    stored["sensor.floor"].pop()
    assert (await call())["rejected"]["2026-01-12"][0] == "incomplete_heat"
    stored["sensor.outdoor_temp"].pop(0)
    assert "incomplete_temperature" in (await call())["rejected"]["2026-01-11"]
    assert co.ua_state is before


async def test_write_failure_or_activity_never_erases_evidence(staged):
    entry, call, stored = staged
    co = entry.runtime_data
    before = co.ua_state
    preview = await call()
    with patch.object(co.store, "async_save_now", AsyncMock(side_effect=OSError)):
        with pytest.raises(OSError):
            await call(apply=True, preview_token=preview["preview_token"])
    assert co.ua_state is before and not co.last_recovery
    old, new = before.rows
    co.ua_state = replace(
        before,
        rows=(replace(old, wood_kwh=1), replace(new, idle_evidence=("Wood stove: fuel_activity",))),
    )
    rejected = (await call())["rejected"]
    assert "fuel_logged" in rejected[old.date]
    assert "fuel_cooldown" in rejected[new.date]
    assert "live_evidence_veto" in rejected[new.date]


def test_hourly_inactivity_screen():
    today = date(2026, 1, 10)
    hours = recovery._hours(today)
    prior = recovery._hours(today - timedelta(days=1))
    spec = {"stove": FUEL, "radiator": {"radiators": [UNIT]}}
    stats = {
        "sensor.stove_temp": {at: {"min": 20, "max": 21} for at in [*prior, *hours]},
        "sensor.burn_minutes": {at: {"min": 0, "max": 0} for at in hours},
    }

    def assess():
        return idle_history.assess(spec, stats, hours, prior, {"radiator"})

    assert assess() == ({"stove": "hourly_idle", "radiator": "owner_confirmed_idle"}, [])
    stats["sensor.stove_temp"][prior[2]]["max"] = 35
    stats["sensor.stove_temp"][hours[2]]["max"] = 25
    stats["sensor.stove_temp"][hours[3]]["max"] = 35
    stats["sensor.stove_temp"].pop(hours[5])
    stats["sensor.burn_minutes"][hours[4]]["max"] = 10
    stats["sensor.burn_minutes"].pop(hours[5])
    stats[UNIT["room_entity"]] = {hours[2]: {"min": 18}}
    stats[UNIT["target_entity"]] = {hours[2]: {"max": 18}}
    stats[UNIT["energy_entity"]] = {hours[3]: {"change": 0.1}}
    proof, reasons = assess()
    assert not proof
    for reason in (
        "fuel_cooldown",
        "temperature_gap",
        "temperature_rise",
        "temperature_high",
        "fuel_activity",
        "activity_gap",
        "radiator_energy_change",
        "radiator_idle_margin_unproven",
    ):
        assert any(item.endswith(reason) for item in reasons)

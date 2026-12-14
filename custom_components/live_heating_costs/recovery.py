"""Admin-only, preview-first recovery of selected rejected UA outcomes."""

from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util

from . import history, idle_history, ua_learner
from .const import DEMAND_MODE_INTERNAL, DOMAIN, UA_ROWS_CAP

SERVICE = "recover_days"
_SCHEMA = vol.Schema(
    {
        vol.Required("entry_id"): str,
        vol.Required("dates"): vol.All([str], vol.Length(min=1, max=UA_ROWS_CAP)),
        vol.Optional("confirmed_idle_sources", default=list): [str],
        vol.Optional("apply", default=False): bool,
        vol.Optional("preview_token"): str,
    }
)


def _midnight(day: date):
    return dt_util.as_utc(dt_util.start_of_local_day(day))


def _hours(day: date):
    first = _midnight(day)
    count = (_midnight(day + timedelta(days=1)) - first) // timedelta(hours=1)
    return [first + timedelta(hours=i) for i in range(count)]


def _evidence(spec, confirmed, days, stats):
    """Index the bounded recorder response and assess it away from HA's event loop."""
    indexed = {
        entity: {history._row_start(row["start"]): row for row in rows}
        for entity, rows in stats.items()
    }
    proof, rejected = {}, {}
    for day in days:
        accepted, issues = idle_history.assess(
            spec, indexed, _hours(day), _hours(day - timedelta(days=1)), confirmed
        )
        proof[day.isoformat()] = accepted
        if issues:
            rejected[day.isoformat()] = issues
    return proof, rejected


async def _read_evidence(hass, spec, confirmed, days, end):
    signals, counters = set(), set()
    for monitor in spec.values():
        if "radiators" in monitor:
            for unit in monitor["radiators"]:
                counters.add(unit["energy_entity"])
                signals.update(
                    unit[key]
                    for key in ("power_entity", "usage_entity", "room_entity", "target_entity")
                )
        else:
            signals.add(monitor["temperature_entity"])
            signals.update(e for e in monitor["activity_entities"] if e.startswith("sensor."))
    start = _midnight(days[0] - timedelta(days=1)) - timedelta(hours=1)
    recorder = history.get_instance(hass)
    stats = {}
    for ids, units, types in (
        (signals, history._TEMP_UNITS, {"min", "max"}),
        (counters, history._ENERGY_UNITS, {"change"}),
    ):
        if ids:
            stats.update(
                await recorder.async_add_executor_job(
                    history.statistics_during_period, hass, start, end, ids, "hour", units, types
                )
            )
    return await recorder.async_add_executor_job(_evidence, spec, confirmed, days, stats)


def _selection(data, state):
    try:
        days = sorted(date.fromisoformat(item) for item in data["dates"])
    except ValueError as err:
        raise ServiceValidationError("Use ISO dates (YYYY-MM-DD)") from err
    if (
        len(set(days)) != len(days)
        or days[-1] >= dt_util.now().date()
        or (days[-1] - days[0]).days >= UA_ROWS_CAP
    ):
        raise ServiceValidationError("Select unique completed days within the history window")
    previous = {row.date: row for row in state.rows}
    if any(day.isoformat() not in previous for day in days):
        raise ServiceValidationError("Only retained outcomes can be reconsidered")
    return days, previous


def _token(co, state, rows, confirmed):
    payload = {
        "entry": co.config_entry.entry_id,
        "monitors": co.idle_monitor.config,
        "profile": co.shadow.signature,
        "inputs": co.shadow.input_signature,
        "confirmed": sorted(confirmed),
        "before": state.to_dict(),
        "after": [row.to_dict() for row in rows],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _coordinator(hass, entry_id):
    for co in hass.data.get(f"{DOMAIN}_coordinators", ()):
        if co.config_entry.entry_id == entry_id:
            return co
    raise ServiceValidationError("Select a loaded Live Heating Costs hub")


async def async_recover(hass, co, data):
    """Read fresh statistics even on apply. Never apply a partial selection."""
    spec = co.idle_monitor.config
    if (
        co._demand_mode != DEMAND_MODE_INTERNAL
        or not co._ua_learning
        or not co._outdoor_temp_entity
        or not spec
        or history.get_instance is None
    ):
        raise ServiceValidationError(
            "Enable internal UA learning and configure idle evidence first"
        )
    confirmed = set(data["confirmed_idle_sources"])
    if not confirmed <= {sid for sid, item in spec.items() if "radiators" in item}:
        raise ServiceValidationError("Only monitored electric sources can be confirmed idle")
    state = co.ua_state
    days, previous = _selection(data, state)
    if all(previous[d.isoformat()].quality for d in days):
        return {"applied": False, "status": "already_accepted", "count": 0}
    start, end = _midnight(days[0]), _midnight(days[-1] + timedelta(days=1))
    proof, rejected = await _read_evidence(hass, spec, confirmed, days, end)
    rows = await history.async_strict_rows(hass, co, co.shadow.config, start, end, proof)
    if rows is None:
        raise ServiceValidationError("Recorder unavailable or invalid heat meter assignments")
    candidates = {row.date: row for row in rows}
    for day in days:
        key = day.isoformat()
        old = previous[key]
        issues = []
        if old.quality or key <= (state.last_quality_date or ""):
            issues.append("already_learned_or_out_of_order")
        if old.wood_kwh or old.wood_estimated:
            issues.append("fuel_logged")
        if (prior := previous.get((day - timedelta(days=1)).isoformat())) and prior.wood_kwh:
            issues.append("fuel_cooldown")
        if any(not item.endswith(": confirmed_idle") for item in old.idle_evidence):
            issues.append("live_evidence_veto")
        if key not in candidates:
            issues.append("incomplete_temperature")
        elif not candidates[key].quality:
            issues.extend(candidates[key].quality_reasons)
            issues.extend(candidates[key].incomplete_sources)
        if issues:
            rejected.setdefault(key, []).extend(issues)
    if rejected:
        if data["apply"]:
            raise ServiceValidationError("Selection contains rejected days. Preview again.")
        return {"applied": False, "status": "rejected", "count": 0, "rejected": rejected}
    if co.ua_state is not state or _coordinator(hass, data["entry_id"]) is not co:
        raise ServiceValidationError("Hub changed during recovery. Preview again.")
    updated = ua_learner.recover_rejected(state, rows)
    token = _token(co, state, rows, confirmed)
    summary = {
        "count": len(rows),
        "first": rows[0].date,
        "last": rows[-1].date,
        "sample_count": updated.sample_count,
        "before_w_per_c": 1000 * ua_learner.effective_ua(state),
        "after_w_per_c": 1000 * ua_learner.effective_ua(updated),
        "confirmed_idle_sources": sorted(confirmed),
    }
    dates = [row.date for row in rows]
    if not data["apply"]:
        return {**summary, "applied": False, "dates": dates, "preview_token": token}
    if token != data.get("preview_token"):
        raise ServiceValidationError("Missing or stale preview token. Preview again.")
    old_audit = co.last_recovery
    co.last_recovery = {
        "summary": {**summary, "applied_at": dt_util.utcnow().isoformat()},
        "token": token,
        "previous": state.to_dict(),
    }
    co.ua_state = updated
    try:
        await co.store.async_save_now(co.store_snapshot())
    except Exception:
        co.ua_state, co.last_recovery = state, old_audit
        co.store.schedule_save(co.store_snapshot())
        raise
    co.async_set_updated_data(co.build_hub_data())
    return {**summary, "applied": True, "dates": dates}


def register(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE):
        return

    async def handle(call: ServiceCall) -> dict:
        co = _coordinator(hass, call.data["entry_id"])
        async with co.recovery_lock:
            return await async_recover(hass, co, call.data)

    async_register_admin_service(
        hass, DOMAIN, SERVICE, handle, schema=_SCHEMA, supports_response=SupportsResponse.ONLY
    )

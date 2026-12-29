"""How the integration follows an appliance over time, in a running Home Assistant."""

from datetime import timedelta

import httpx
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.vzug import coordinator

from .appliance import ApplianceNetwork
from .common import setup_appliance

DISHWASHER = "adora_dish_v6000"


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta) -> None:
    """Let 'delta' pass: for the clock the coordinators read, and for their timers."""
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_running_program(
    hass: HomeAssistant, appliances: ApplianceNetwork, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to("2026-01-15 12:00:30+00:00")
    appliance = appliances.add(DISHWASHER)
    status = appliance.response_json("ai_get_devicestatus.json")
    await setup_appliance(hass, appliance)
    assert hass.states.get("sensor.adora_sl_program").state == "standby"
    assert hass.states.get("sensor.adora_sl_program_end").state == "unknown"

    # someone starts 'Eco' at the appliance, 1h30 to go
    running = {
        **status,
        "Inactive": "false",
        "Program": "Eco",
        "ProgramEnd": {"End": "1h30", "EndType": "1"},
    }
    appliance.set_json("ai", "getDeviceStatus", running)
    await _tick(hass, freezer, coordinator.STATE_COORD_IDLE_PROBE_INTERVAL)

    assert hass.states.get("sensor.adora_sl_program").state == "Eco"
    end = hass.states.get("sensor.adora_sl_program_end").state
    assert end == "2026-01-15T13:35:00+00:00"

    # a few minutes later, the end only moves by what the appliance reports
    appliance.set_json(
        "ai",
        "getDeviceStatus",
        {**running, "ProgramEnd": {"End": "1h25", "EndType": "1"}},
    )
    await _tick(hass, freezer, coordinator.STATE_COORD_ACTIVE_INTERVAL)
    assert hass.states.get("sensor.adora_sl_program_end").state == end

    appliance.set_json("ai", "getDeviceStatus", status)
    await _tick(hass, freezer, coordinator.STATE_COORD_ACTIVE_INTERVAL)
    assert hass.states.get("sensor.adora_sl_program").state == "standby"
    assert hass.states.get("sensor.adora_sl_program_end").state == "unknown"


async def test_standby_leaves_the_appliance_alone(
    hass: HomeAssistant, appliances: ApplianceNetwork, freezer: FrozenDateTimeFactory
) -> None:
    appliance = appliances.add(DISHWASHER)
    await setup_appliance(hass, appliance)

    appliance.calls.clear()
    await _tick(hass, freezer, coordinator.STATE_COORD_IDLE_INTERVAL)
    # only the AI module is asked, 'getDeviceStatus' would wake the appliance
    assert appliance.commands("ai") == ["getLastPUSHNotifications"]
    assert "getDeviceStatus" not in appliance.commands()


async def test_unreachable_appliance_becomes_unavailable(
    hass: HomeAssistant, appliances: ApplianceNetwork, freezer: FrozenDateTimeFactory
) -> None:
    appliance = appliances.add(DISHWASHER)
    await setup_appliance(hass, appliance)
    assert hass.states.get("sensor.adora_sl_last_notification").state != "unavailable"

    entity_ids = hass.states.async_entity_ids()

    appliance.reachable = False
    await _tick(hass, freezer, coordinator.STATE_COORD_IDLE_INTERVAL)
    assert {hass.states.get(e).state for e in entity_ids} == {"unavailable"}

    appliance.reachable = True
    await _tick(hass, freezer, coordinator.STATE_COORD_IDLE_INTERVAL)
    assert "unavailable" not in {hass.states.get(e).state for e in entity_ids}


async def test_busy_config_tree_keeps_the_settings(
    hass: HomeAssistant, appliances: ApplianceNetwork, freezer: FrozenDateTimeFactory
) -> None:
    """A busy appliance answers 'getCategories' with '[]', that must not stick."""
    appliance = appliances.add(DISHWASHER)
    await setup_appliance(hass, appliance)
    entity_id = "switch.adora_sl_kindersicherung"
    before = hass.states.get(entity_id).state

    appliance.set_json("hh", "getCategories", [])
    for _ in range(coordinator.CONFIG_MAX_STALE_UPDATES):
        await _tick(hass, freezer, coordinator.CONFIG_COORD_INTERVAL)
        assert hass.states.get(entity_id).state == before

    await _tick(hass, freezer, coordinator.CONFIG_COORD_INTERVAL)
    assert hass.states.get(entity_id).state == "unavailable"


async def test_program_poll_keeps_the_selection_on_errors(
    hass: HomeAssistant, appliances: ApplianceNetwork, freezer: FrozenDateTimeFactory
) -> None:
    appliance = appliances.add(DISHWASHER)
    await setup_appliance(hass, appliance)
    entity_id = "select.adora_sl_program_selection"
    before = hass.states.get(entity_id).state

    appliance.set_response("hh", "getProgram", httpx.Response(503))
    await _tick(hass, freezer, coordinator.PROGRAM_COORD_INTERVAL)
    assert hass.states.get(entity_id).state == before


async def test_new_setting_becomes_an_entity(
    hass: HomeAssistant, appliances: ApplianceNetwork, freezer: FrozenDateTimeFactory
) -> None:
    """A setting the appliance lists later (ex. after an update) gets its entity."""
    appliance = appliances.add("combi_cooler_v4000")
    await setup_appliance(hass, appliance)
    assert hass.states.get("switch.kuhlschrank_eco_modus") is None

    categories = appliance.response_json("hh_get_categories.json")
    categories[0]["commands"].append("ECO_MODE")
    details = {
        "type": "boolean",
        "description": "Eco-Modus",
        "command": "ECO_MODE",
        "value": "true",
        "alterable": True,
    }

    def categories_answer(command: str):
        def answer(value: str | None) -> httpx.Response:
            if command == "getCategories":
                return httpx.Response(200, json=[c["id"] for c in categories])
            return httpx.Response(200, json=categories[0]["commands"])

        return answer

    def command_answer(value: str | None) -> httpx.Response:
        if value == "ECO_MODE":
            return httpx.Response(200, json=details)
        return appliance._answer_hh("getCommand", value)

    appliance.set_response("hh", "getCategories", categories_answer("getCategories"))
    appliance.set_response("hh", "getCommands", categories_answer("getCommands"))
    appliance.set_response("hh", "getCommand", command_answer)
    await _tick(hass, freezer, coordinator.CONFIG_COORD_INTERVAL)

    assert hass.states.get("switch.kuhlschrank_eco_modus").state == "on"
    # the others are still there, once
    assert len(hass.states.async_entity_ids("switch")) == len(
        set(hass.states.async_entity_ids("switch"))
    )
    assert hass.states.get("switch.kuhlschrank_turalarm").state == "on"


async def test_timer_ringing_shows_right_when_it_runs_out(
    hass: HomeAssistant, appliances: ApplianceNetwork, freezer: FrozenDateTimeFactory
) -> None:
    """The zones are asked again when the kitchen timer runs out (#207).

    The appliance rings until someone stops the timer. With only the regular
    poll, a ring that is stopped within half a minute never shows.
    """
    appliance = appliances.add("combair_steamer_v6000_76c")
    programs = appliance.response_json("hh_get_getprogram.json")
    countdown = next(zone for zone in programs if zone.get("zone") == "countdown1")

    def answer(value: str | None) -> httpx.Response:
        return httpx.Response(200, json=programs)

    appliance.set_response("hh", "getProgram", answer)
    await setup_appliance(hass, appliance)
    ringing = "binary_sensor.combairsteamer_v6000_76c_timer_ringing"

    # a one minute timer, 12 s left at the next poll
    countdown.update(
        status="active",
        duration={"set": 60, "act": 12, "min": 10, "max": 259200, "step": 10},
    )
    await _tick(hass, freezer, coordinator.ZONE_COORD_INTERVAL)
    assert hass.states.get(ringing).state == "off"

    # it runs out and rings
    countdown.update(
        status="idle",
        duration={"set": 60, "act": 0, "min": 10, "max": 259200, "step": 10},
    )
    await _tick(hass, freezer, timedelta(seconds=15))
    assert hass.states.get(ringing).state == "on"


async def test_no_extra_poll_without_a_running_timer(
    hass: HomeAssistant, appliances: ApplianceNetwork, freezer: FrozenDateTimeFactory
) -> None:
    appliance = appliances.add("combair_steamer_v6000_76c")
    await setup_appliance(hass, appliance)
    appliance.calls.clear()

    await _tick(hass, freezer, timedelta(seconds=15))
    assert "getProgram" not in appliance.commands("hh")


async def test_extra_poll_is_cancelled_on_unload(
    hass: HomeAssistant, appliances: ApplianceNetwork, freezer: FrozenDateTimeFactory
) -> None:
    appliance = appliances.add("combair_steamer_v6000_76c")
    programs = appliance.response_json("hh_get_getprogram.json")
    for zone in programs:
        if zone.get("zone") == "countdown1":
            zone.update(
                status="active",
                duration={"set": 60, "act": 12, "min": 10, "max": 259200, "step": 10},
            )
    appliance.set_json("hh", "getProgram", programs)
    entry = await setup_appliance(hass, appliance)
    shared = entry.runtime_data
    assert shared._timer_expiry_unsub is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert shared._timer_expiry_unsub is None
    appliance.calls.clear()
    await _tick(hass, freezer, timedelta(seconds=15))
    assert appliance.calls == []

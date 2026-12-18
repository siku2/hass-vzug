"""The refrigerator entities and the zone coordinator, without a running Home Assistant."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from custom_components.vzug import zones
from custom_components.vzug.binary_sensor import Door
from custom_components.vzug.coordinator import Shared
from custom_components.vzug.number import BoostDuration, Timer, ZoneTemperature
from custom_components.vzug.number import _zone_entities as number_entities
from custom_components.vzug.sensor import ModeSensor, TimeLeft
from custom_components.vzug.sensor import _zone_entities as sensor_entities
from custom_components.vzug.switch import Mode, TimedFunction
from custom_components.vzug.switch import _zone_entities as switch_entities

from .test_zones import COMBI_COOLER

MODES = {
    "HolidayMode": "false",
    "SilentPlusMode": "true",
    "SabbatMode": "0",
    "TemperatureUnit": "°C",
}


def _shared(raw=COMBI_COOLER, modes=MODES):
    coord = MagicMock()
    coord.data = zones.ZoneState(zones=zones.index_zones(raw), modes=dict(modes))
    coord.async_request_refresh = AsyncMock()
    coord.last_update_success = True
    return SimpleNamespace(
        zone_coord=coord,
        zone_kinds=zones.zone_kinds(coord.data.zones),
        state_coord=MagicMock(last_update_success=True),
        client=MagicMock(set_zone_value=AsyncMock(), set_cmd_value=AsyncMock()),
        unique_id_prefix="fc:1b:ff:06:6e:8e",
        device_info={},
        boost_hours={},
    )


def test_entities_created_for_a_combi_cooler():
    shared = _shared()
    numbers = number_entities(shared)
    switches = switch_entities(shared)
    sensors = sensor_entities(shared)

    assert [type(e).__name__ for e in numbers] == [
        "ZoneTemperature",
        "ZoneTemperature",
        "BoostDuration",
        "BoostDuration",
        "BoostDuration",
        "Timer",
    ]
    # PartyCooling covers both zones, so it gets one switch
    assert [e.vzug_key for e in switches] == [
        "superCool",
        "superFreeze",
        "partyCooling",
        "HolidayMode",
        "SilentPlusMode",
    ]
    assert [e.vzug_key for e in sensors] == [
        "superCool",
        "superFreeze",
        "partyCooling",
        "SabbatMode",
    ]
    unique_ids = [e.unique_id for e in (*numbers, *switches, *sensors)]
    assert len(unique_ids) == len(set(unique_ids))


def test_no_entities_without_zones():
    shared = SimpleNamespace(zone_coord=None)
    assert number_entities(shared) == []
    assert switch_entities(shared) == []
    assert sensor_entities(shared) == []


@pytest.mark.asyncio
async def test_temperature():
    shared = _shared()
    fridge = ZoneTemperature(shared, zone="fridge1")
    assert fridge.translation_key == "temperature_fridge"
    assert (fridge.native_value, fridge.native_min_value, fridge.native_max_value) == (
        6.0,
        3.0,
        8.0,
    )
    assert fridge.native_unit_of_measurement == "°C"

    await fridge.async_set_native_value(7.0)
    shared.client.set_zone_value.assert_awaited_once_with("fridge1", "temp", "7")
    shared.zone_coord.async_request_refresh.assert_awaited()


@pytest.mark.asyncio
async def test_timed_function_uses_the_configured_duration():
    shared = _shared()
    duration = BoostDuration(shared, zone="fridge1", key="superCool")
    assert duration.native_value == 12.0
    assert duration.native_max_value == 24.0

    duration.async_write_ha_state = MagicMock()
    await duration.async_set_native_value(3)

    switch = TimedFunction(shared, zone="fridge1", key="superCool")
    assert switch.is_on is False
    await switch.async_turn_on()
    shared.client.set_zone_value.assert_awaited_with("fridge1", "superCool", "10800")
    await switch.async_turn_off()
    shared.client.set_zone_value.assert_awaited_with("fridge1", "superCool", "0")


def test_running_function_and_time_left():
    shared = _shared()
    assert TimedFunction(shared, zone="freezer1", key="superFreeze").is_on is True
    # 3596 s left, rounded up
    assert TimeLeft(shared, zone="freezer1", key="superFreeze").native_value == 60
    assert TimeLeft(shared, zone="fridge1", key="superCool").native_value == 0


@pytest.mark.asyncio
async def test_timer_in_minutes():
    shared = _shared()
    timer = Timer(shared, zone="countdown1")
    assert timer.native_value == 10.0
    assert timer.native_max_value == 595.0
    await timer.async_set_native_value(5)
    shared.client.set_zone_value.assert_awaited_with("countdown1", "duration", "300")
    await timer.async_set_native_value(0)
    shared.client.set_zone_value.assert_awaited_with("countdown1", "duration", "0")


@pytest.mark.asyncio
async def test_modes():
    shared = _shared()
    holiday = Mode(shared, mode="HolidayMode")
    silent = Mode(shared, mode="SilentPlusMode")
    assert holiday.is_on is False
    assert silent.is_on is True
    await holiday.async_turn_on()
    shared.client.set_cmd_value.assert_awaited_with("HolidayMode", "true")
    assert ModeSensor(shared, mode="SabbatMode").native_value == "off"


def test_doors():
    shared = _shared()
    assert Door(shared, zone="fridge1").is_on is False
    assert Door(shared, zone="freezer1").is_on is True
    assert Door(shared, zone="freezer1").translation_key == "door_freezer"
    with_oven = _shared(
        [*COMBI_COOLER, {"zone": "cookingChamber1", "doorClosed": True}]
    )
    oven = Door(with_oven, zone="cookingChamber1")
    assert oven.translation_key is None
    assert oven.name == "Door cookingChamber1"


def test_zone_disappearing_makes_entities_unavailable():
    shared = _shared()
    fridge = ZoneTemperature(shared, zone="fridge1")
    shared.zone_coord.data = zones.ZoneState(zones={}, modes={})
    assert fridge.available is False


@pytest.fixture
def bare_shared():
    instance = Shared.__new__(Shared)
    instance.hass = MagicMock()
    instance.config_entry = MagicMock()
    instance.client = MagicMock()
    instance.zone_coord = None
    instance.zone_kinds = {}
    instance._zone_modes = ()
    instance._zone_stale_count = 0
    instance.program_zone = None
    return instance


@pytest.mark.asyncio
async def test_setup_zones_skips_appliances_without_zones(bare_shared):
    bare_shared.client.get_raw_programs = AsyncMock(return_value=[{"status": "idle"}])
    await bare_shared._setup_zones()
    assert bare_shared.zone_coord is None


@pytest.mark.asyncio
async def test_setup_zones_probes_the_modes(bare_shared, monkeypatch):
    bare_shared.client.get_raw_programs = AsyncMock(return_value=COMBI_COOLER)

    async def get_cmd_value(name, attempts=2):
        if name == "SabbatMode":
            request = httpx.Request("GET", "http://x")
            raise httpx.HTTPStatusError(
                "404", request=request, response=httpx.Response(404, request=request)
            )
        return MODES[name]

    bare_shared.client.get_cmd_value = get_cmd_value
    coordinator = MagicMock(async_config_entry_first_refresh=AsyncMock())
    monkeypatch.setattr(
        "custom_components.vzug.coordinator.DataUpdateCoordinator",
        MagicMock(return_value=coordinator),
    )
    await bare_shared._setup_zones()
    assert bare_shared.zone_coord is coordinator
    assert bare_shared._zone_modes == (
        "HolidayMode",
        "SilentPlusMode",
        "TemperatureUnit",
    )

    bare_shared.zone_coord.data = None
    state = await bare_shared._fetch_zones()
    assert list(state.zones) == ["fridge1", "freezer1", "countdown1"]
    assert state.modes == {
        "HolidayMode": "false",
        "SilentPlusMode": "true",
        "TemperatureUnit": "°C",
    }


@pytest.mark.asyncio
async def test_fetch_zones_keeps_previous_data_for_a_while(bare_shared):
    previous = zones.ZoneState(zones=zones.index_zones(COMBI_COOLER), modes={})
    bare_shared.zone_coord = MagicMock(data=previous)
    bare_shared.client.get_raw_programs = AsyncMock(side_effect=httpx.ReadTimeout("x"))
    for _ in range(3):
        assert await bare_shared._fetch_zones() is previous
    with pytest.raises(Exception):
        await bare_shared._fetch_zones()


# what an AdoraDish V4000 answers to 'getProgram {"id": <id>}'
DISHWASHER_NAMES = {
    50: "Eco",
    51: "Automatic",
    86: "Quick",
    54: "Intensive",
    57: "Glass",
    58: "Fondue/Raclette",
    59: "Hygiene",
    61: "Pre-rinsing",
}


@pytest.mark.asyncio
async def test_setup_programs_learns_the_names(bare_shared, monkeypatch):
    bare_shared.program_coord = None
    bare_shared._program_names = {}
    bare_shared.client.get_raw_programs = AsyncMock(return_value=[{"status": "idle"}])
    # 9999 is a program the V-ZUG app doesn't know, its name comes from the appliance
    bare_shared.client.get_all_program_ids = AsyncMock(
        return_value=[*DISHWASHER_NAMES, 9999]
    )
    bare_shared.client.get_program_details = AsyncMock(
        side_effect=lambda pid: {"id": pid, "name": "Brand new"}
    )
    coordinator = MagicMock(async_config_entry_first_refresh=AsyncMock(), data=None)
    monkeypatch.setattr(
        "custom_components.vzug.coordinator.DataUpdateCoordinator",
        MagicMock(return_value=coordinator),
    )

    await bare_shared._setup_zones()

    assert bare_shared.zone_coord is None
    assert bare_shared.program_coord is coordinator
    # the app's names, as translation keys, whatever language the appliance speaks
    assert bare_shared._program_names == {
        pid: zones.program_key(name) for pid, name in DISHWASHER_NAMES.items()
    } | {9999: "Brand new"}
    bare_shared.client.get_program_details.assert_awaited_once_with(9999)

    bare_shared.client.get_raw_programs = AsyncMock(
        return_value=[{"id": 50, "name": "Eco", "status": "selected"}]
    )
    state = await bare_shared._fetch_programs()
    assert state.current["id"] == 50


@pytest.mark.asyncio
async def test_program_select():
    from custom_components.vzug.select import ProgramSelect

    coord = MagicMock(async_request_refresh=AsyncMock(), last_update_success=True)
    coord.data = zones.ProgramState(names=DISHWASHER_NAMES, current=None)
    shared = SimpleNamespace(
        program_coord=coord,
        client=MagicMock(set_program=AsyncMock()),
        unique_id_prefix="fc:1b:ff:06:01:da",
        device_info={},
    )
    select = ProgramSelect(shared)
    assert select.options == [
        "eco",
        "automatic",
        "quick",
        "intensive",
        "glass",
        "fondue_raclette",
        "hygiene",
        "pre_rinsing",
    ]
    assert select.current_option is None

    await select.async_select_option("quick")
    shared.client.set_program.assert_awaited_once_with(86)

    coord.data = zones.ProgramState(
        names=DISHWASHER_NAMES,
        current={"id": 50, "status": "selected", "duration": {"set": 21300}},
    )
    assert select.current_option == "eco"
    attributes = select.extra_state_attributes
    assert attributes["status"] == "selected"
    assert attributes["duration_seconds"] == 21300
    # descriptions are shown in English when there is no Home Assistant language
    assert "dishes" in attributes["description"]


@pytest.mark.asyncio
async def test_send_program_sends_what_the_app_sends():
    from custom_components.vzug.button import SendProgram

    eco = {
        "id": 50,
        "name": "Eco",
        "status": "selected",
        "starttime": {"min": 0, "max": 86400, "step": 600},
        "duration": {"set": 21300},
        "energySaving": {"set": False, "options": [True, False]},
        "optiStart": {"set": False},
        "partialload": {"set": False, "options": [True, False]},
        "rinsePlus": {"set": False, "options": [True, False]},
        "dryPlus": {"set": True, "options": [True, False]},
    }
    coord = MagicMock(
        async_request_refresh=AsyncMock(),
        async_refresh=AsyncMock(),
        last_update_success=True,
    )
    coord.data = zones.ProgramState(names=DISHWASHER_NAMES, current=eco)
    shared = SimpleNamespace(
        program_coord=coord,
        client=MagicMock(set_program=AsyncMock()),
        unique_id_prefix="fc:1b:ff:06:01:da",
        device_info={},
        start_delay_hours=0.0,
    )
    await SendProgram(shared).async_press()
    shared.client.set_program.assert_awaited_once_with(
        50,
        {
            "energySaving": False,
            "partialload": False,
            "rinsePlus": False,
            "dryPlus": True,
        },
    )

    coord.data = zones.ProgramState(names=DISHWASHER_NAMES, current=None)
    from homeassistant.exceptions import HomeAssistantError

    with pytest.raises(HomeAssistantError):
        await SendProgram(shared).async_press()


def _dishwasher_shared(current):
    coord = MagicMock(
        async_request_refresh=AsyncMock(),
        async_refresh=AsyncMock(),
        last_update_success=True,
    )
    coord.data = zones.ProgramState(names=DISHWASHER_NAMES, current=current)
    return SimpleNamespace(
        program_coord=coord,
        client=MagicMock(set_program=AsyncMock(), stop_program=AsyncMock()),
        unique_id_prefix="fc:1b:ff:06:01:da",
        device_info={},
        start_delay_hours=0.0,
    )


QUICK_SELECTED = {
    "id": 86,
    "name": "Quick",
    "status": "selected",
    "starttime": {"min": 0, "max": 86400, "step": 600},
    "duration": {"set": 2400},
    "rinsePlus": {"set": False, "options": [True, False]},
}


@pytest.mark.asyncio
async def test_send_program_adds_the_start_delay_once():
    from custom_components.vzug.button import SendProgram

    shared = _dishwasher_shared(QUICK_SELECTED)
    shared.start_delay_hours = 2.0
    await SendProgram(shared).async_press()
    shared.client.set_program.assert_awaited_once_with(
        86, {"rinsePlus": False, "starttime": 7200}
    )
    # the delay was for that program only
    assert shared.start_delay_hours == 0.0
    shared.client.set_program.reset_mock()
    await SendProgram(shared).async_press()
    shared.client.set_program.assert_awaited_once_with(86, {"rinsePlus": False})


@pytest.mark.asyncio
async def test_stop_program_sends_idle():
    from custom_components.vzug.button import StopProgram

    shared = _dishwasher_shared({"id": 54, "status": "active"})
    await StopProgram(shared).async_press()
    shared.client.stop_program.assert_awaited_once_with()
    shared.program_coord.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_delay_number_keeps_the_value_and_follows_the_program_limit():
    from custom_components.vzug.number import StartDelay

    shared = _dishwasher_shared(QUICK_SELECTED)
    number = StartDelay(shared)
    number.async_write_ha_state = MagicMock()
    assert number.native_value == 0.0
    assert number.native_max_value == 24.0
    await number.async_set_native_value(3.0)
    assert shared.start_delay_hours == 3.0
    shared.program_coord.data = zones.ProgramState(
        names=DISHWASHER_NAMES,
        current={**QUICK_SELECTED, "starttime": {"min": 0, "max": 43200, "step": 600}},
    )
    assert number.native_max_value == 12.0


def test_program_info_for_an_oven_zone():
    from datetime import timedelta

    from custom_components.vzug.sensor import ProgramInfoBase, ZoneProgramInfo

    raw = [
        {
            "id": 4,
            "status": "active",
            "zone": "cookingChamber1",
            "duration": {"set": 3600, "act": 600},
        },
        {"status": "idle", "zone": "countdown1", "duration": {"set": 300}},
    ]
    shared = _shared(raw=raw, modes={})
    entities = [e for e in sensor_entities(shared) if isinstance(e, ZoneProgramInfo)]
    # the timer zone has its own entities
    assert [(e.vzug_zone, e.vzug_kind) for e in entities] == [
        ("cookingChamber1", kind) for kind in ProgramInfoBase.KINDS
    ]
    state, end, start = entities
    assert state.native_value == "active"
    fetched = shared.zone_coord.data.fetched_at
    assert end.native_value == fetched + timedelta(seconds=600)
    assert start.native_value is None


def test_program_info_of_a_disappearing_zone_is_unavailable():
    from custom_components.vzug.sensor import ZoneProgramInfo

    shared = _shared(raw=[{"id": 4, "status": "active", "zone": "cookingChamber1"}])
    state = ZoneProgramInfo(shared, zone="cookingChamber1", kind="program_state")
    assert state.available is True
    shared.zone_coord.data = zones.ZoneState(zones={}, modes={})
    assert state.available is False


def test_program_info_while_a_dishwasher_runs():
    from datetime import timedelta

    from custom_components.vzug.sensor import MainProgramInfo

    shared = _dishwasher_shared(
        {**QUICK_SELECTED, "status": "timed", "starttime": {"act": 600}}
    )
    fetched = shared.program_coord.data.fetched_at
    assert MainProgramInfo(shared, kind="program_state").native_value == "timed"
    assert MainProgramInfo(shared, kind="program_start_time").native_value == (
        fetched + timedelta(seconds=600)
    )
    shared.program_coord.data = zones.ProgramState(
        names=DISHWASHER_NAMES,
        current={**QUICK_SELECTED, "status": "active", "duration": {"act": 1200}},
    )
    fetched = shared.program_coord.data.fetched_at
    assert MainProgramInfo(shared, kind="program_state").native_value == "active"
    assert MainProgramInfo(shared, kind="program_end_time").native_value == (
        fetched + timedelta(seconds=1200)
    )


def test_program_info_while_a_dishwasher_is_idle():
    from custom_components.vzug.sensor import MainProgramInfo

    coord = MagicMock()
    coord.data = zones.ProgramState(names=DISHWASHER_NAMES, current=None)
    shared = SimpleNamespace(unique_id_prefix="x", device_info={}, program_coord=coord)
    assert MainProgramInfo(shared, kind="program_state").native_value == "idle"
    assert MainProgramInfo(shared, kind="program_end_time").native_value is None


@pytest.mark.asyncio
async def test_errors_come_from_hh_device_status():
    from custom_components.vzug.api import VZugApi

    api = VZugApi(base_url="http://example.com")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            api, "_command", AsyncMock(return_value={"displayedErrors": ["E12"]})
        )
        assert await api.get_errors() == ["E12"]
        mp.setattr(api, "_command", AsyncMock(return_value={"errors": []}))
        assert await api.get_errors() == []
        # firmware without 'displayedErrors' only has the 'errors' list
        mp.setattr(api, "_command", AsyncMock(return_value={"errors": ["E12"]}))
        assert await api.get_errors() == ["E12"]


@pytest.mark.asyncio
async def test_errors_ignore_internal_codes_the_display_doesnt_show():
    """An AdoraWash V6000 lists E117 in 'errors' while its display is clear."""
    from custom_components.vzug.api import VZugApi

    api = VZugApi(base_url="http://example.com")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            api,
            "_command",
            AsyncMock(return_value={"errors": ["E117"], "displayedErrors": []}),
        )
        assert await api.get_errors() == []

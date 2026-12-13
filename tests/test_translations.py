"""The translation and icon files fit together and fit the entities."""

import json
from pathlib import Path
from typing import get_args

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.vzug import api, zones
from custom_components.vzug.binary_sensor import Door, ProgramFlag
from custom_components.vzug.number import BoostDuration, ZoneTemperature
from custom_components.vzug.sensor import (
    DoorOpenDuration,
    DoorOpenings,
    ModeSensor,
    ProgramInfoKind,
    ProgramValue,
    TimeLeft,
    ZoneProgramInfo,
)
from custom_components.vzug.switch import Mode, TimedFunction
from custom_components.vzug.translation import TranslationKey

from .appliance import DEVICES, ApplianceNetwork
from .common import setup_appliance

COMPONENT = Path(__file__).parent.parent / "custom_components" / "vzug"
LANGUAGES = sorted(p.stem for p in (COMPONENT / "translations").glob("*.json"))


def _load(path: Path) -> dict:
    return json.loads(path.read_text())


def _keys(data: dict, prefix: str = "") -> set[str]:
    keys = set()
    for key, value in data.items():
        if isinstance(value, dict):
            keys |= _keys(value, f"{prefix}{key}.")
        else:
            keys.add(f"{prefix}{key}")
    return keys


def test_every_icon_has_a_translated_entity() -> None:
    english = _load(COMPONENT / "translations" / "en.json")["entity"]
    icons = _load(COMPONENT / "icons.json")["entity"]
    for platform, entities in icons.items():
        for key in entities:
            assert key in english.get(platform, {}), f"{platform}.{key}"


# (platform, table, the appliance keys it must cover or None for any subset)
KEY_TABLES = [
    ("binary_sensor", Door.ZONE_KEYS, None),
    ("binary_sensor", ProgramFlag.KEYS, zones.ProgramFlagKey),
    ("number", ZoneTemperature.ZONE_KEYS, None),
    ("number", BoostDuration.KEYS, zones.TimedKey),
    ("sensor", TimeLeft.KEYS, zones.TimedKey),
    ("sensor", ModeSensor.KEYS, zones.SensorMode),
    ("sensor", DoorOpenings.KEYS, api.DoorOpeningPeriod),
    ("sensor", DoorOpenDuration.KEYS, api.DoorOpeningPeriod),
    ("sensor", ProgramValue.KEYS, zones.ProgramValueKey),
    *(("sensor", keys, None) for keys in ZoneProgramInfo.ZONE_KEYS.values()),
    ("switch", TimedFunction.KEYS, zones.TimedKey),
    ("switch", Mode.KEYS, zones.SwitchMode),
]


def test_translation_key_type_matches_english() -> None:
    english = _load(COMPONENT / "translations" / "en.json")["entity"]
    keys = {key for platform in english.values() for key in platform}
    assert set(get_args(TranslationKey.__value__)) == keys


@pytest.mark.parametrize(("platform", "table", "covers"), KEY_TABLES)
def test_key_tables_fit_their_platform(platform, table, covers) -> None:
    english = _load(COMPONENT / "translations" / "en.json")["entity"]
    for key in table.values():
        assert "name" in english[platform].get(key, {}), f"{platform}.{key}"
    if covers is not None:
        assert set(table) == set(get_args(covers.__value__))


def test_program_info_has_a_table_per_kind() -> None:
    assert set(ZoneProgramInfo.ZONE_KEYS) == set(get_args(ProgramInfoKind.__value__))


@pytest.mark.parametrize("language", LANGUAGES)
def test_languages_have_no_unknown_keys(language: str) -> None:
    english = _keys(_load(COMPONENT / "translations" / "en.json"))
    other = _keys(_load(COMPONENT / "translations" / f"{language}.json"))
    assert other - english == set()


@pytest.mark.parametrize("language", LANGUAGES)
def test_exceptions_and_flow_are_translated(language: str) -> None:
    english = _load(COMPONENT / "translations" / "en.json")
    other = _load(COMPONENT / "translations" / f"{language}.json")
    for section in ("config", "exceptions", "issues"):
        assert _keys(other[section]) == _keys(english[section]), section


@pytest.mark.parametrize("device", DEVICES)
async def test_every_entity_is_translated(
    hass: HomeAssistant, appliances: ApplianceNetwork, device: str
) -> None:
    english = _load(COMPONENT / "translations" / "en.json")["entity"]
    entry = await setup_appliance(hass, appliances.add(device))
    for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        if entity.translation_key is not None:
            assert "name" in english[entity.domain][entity.translation_key], (
                entity.entity_id
            )
        else:
            # only the settings the appliance names itself, and unknown zones
            assert entity.original_name, entity.entity_id

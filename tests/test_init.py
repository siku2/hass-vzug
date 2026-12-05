"""Setting the integration up in a running Home Assistant, against simulated appliances."""

import logging
from pathlib import Path

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .appliance import DEVICES, ApplianceNetwork
from .common import mock_entry, setup_appliance

COMPONENT = Path(__file__).parent.parent / "custom_components" / "vzug"


@pytest.mark.parametrize("device", DEVICES)
async def test_setup_and_unload(
    hass: HomeAssistant, appliances: ApplianceNetwork, device: str
) -> None:
    appliance = appliances.add(device)
    entry = mock_entry(appliance)
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    device_entry = dr.async_get(hass).async_get_device_by_connection(
        (dr.CONNECTION_NETWORK_MAC, dr.format_mac(appliance.mac_address)),
        entry.entry_id,
    )
    assert device_entry is not None
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert entities
    assert all(e.device_id == device_entry.id for e in entities)
    assert len({e.unique_id for e in entities}) == len(entities)
    unavailable = [
        e.entity_id
        for e in entities
        if (state := hass.states.get(e.entity_id)) and state.state == STATE_UNAVAILABLE
    ]
    assert not unavailable

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_unreachable_appliance_retries_setup(
    hass: HomeAssistant, appliances: ApplianceNetwork
) -> None:
    appliance = appliances.add("adora_dish_v6000")
    appliance.reachable = False
    entry = mock_entry(appliance)
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_wrong_credentials_start_reauth(
    hass: HomeAssistant, appliances: ApplianceNetwork
) -> None:
    appliance = appliances.add("adora_dish_v6000", username="admin", password="secret")
    entry = mock_entry(appliance, password="wrong")
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]


async def test_digest_credentials_work(
    hass: HomeAssistant, appliances: ApplianceNetwork
) -> None:
    appliance = appliances.add("adora_dish_v6000", username="admin", password="secret")
    entry = mock_entry(appliance)
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_entry_without_unique_id_gets_one(
    hass: HomeAssistant, appliances: ApplianceNetwork
) -> None:
    """Entries from before the config flow set a unique id, reauth needs one."""
    appliance = appliances.add("adora_dish_v6000")
    entry = mock_entry(appliance)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, unique_id=None)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.unique_id == dr.format_mac(appliance.mac_address)


async def test_setup_uses_no_deprecated_api(
    hass: HomeAssistant,
    appliances: ApplianceNetwork,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Home Assistant reports deprecated calls in the log, not as exceptions."""
    caplog.set_level(logging.WARNING)
    await setup_appliance(hass, appliances.add("adora_dish_v6000"))

    reports = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("homeassistant.helpers.")
        and "vzug" in record.getMessage()
    ]
    assert reports == []


def test_no_deprecated_aliases() -> None:
    """Deprecated aliases warn when they are imported, so check the sources.

    UndefinedType is deprecated since Home Assistant 2026.12. Its replacement,
    Undefined, doesn't exist in older releases, so it is not used at all.
    """
    for path in COMPONENT.rglob("*.py"):
        assert "UndefinedType" not in path.read_text(), path

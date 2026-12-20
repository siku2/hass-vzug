"""Setting the integration up in a running Home Assistant, against simulated appliances."""

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .appliance import DEVICES, ApplianceNetwork
from .common import mock_entry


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


async def test_appliance_asking_for_credentials_starts_reauth(
    hass: HomeAssistant, appliances: ApplianceNetwork
) -> None:
    """An entry set up without credentials, after the appliance starts asking for them."""
    appliance = appliances.add("adora_dish_v6000", username="admin", password="secret")
    entry = mock_entry(appliance, username=None, password=None)
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]


async def test_pre_2_2_entry_asking_for_credentials_starts_reauth(
    hass: HomeAssistant, appliances: ApplianceNetwork
) -> None:
    """Migrating an entry from before 2.2 doesn't fail when the appliance wants credentials."""
    appliance = appliances.add("adora_dish_v6000", username="admin", password="secret")
    entry = mock_entry(appliance, username=None, password=None)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, minor_version=1)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert (entry.version, entry.minor_version) == (2, 1)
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

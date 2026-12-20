import logging
from collections.abc import Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from yarl import URL

from . import api
from .const import CONF_BASE_URL
from .coordinator import Shared, VZugConfigEntry

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.UPDATE,
]


async def async_setup_entry(hass: HomeAssistant, entry: VZugConfigEntry) -> bool:
    """Set up V-ZUG from a config entry."""
    base_url = URL(entry.data[CONF_BASE_URL])
    credentials = _credentials(entry.data)
    shared = Shared(hass, entry, base_url, credentials)
    await shared.async_config_entry_first_refresh()
    entry.runtime_data = shared
    # entries created before the config flow set a unique id, reauth needs one
    if entry.unique_id is None and shared.unique_id_prefix:
        hass.config_entries.async_update_entry(entry, unique_id=shared.unique_id_prefix)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: VZugConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    version_tuple = (entry.version, entry.minor_version)
    _LOGGER.debug("migrating from version %s.%s", entry.version, entry.minor_version)

    if version_tuple > (2, 2):
        # downgrade is not supported
        return False

    new_data = entry.data.copy()

    if version_tuple < (2, 0):
        # version 2 switched from using 'host' to 'base_url' in the config to allow for http / https differentiation
        base_url = URL(new_data.pop("host"))
        if not base_url.is_absolute():
            base_url = URL(f"http://{base_url}")
        new_data[CONF_BASE_URL] = str(base_url)

    if version_tuple < (2, 2):
        # version 2.2 switches from using 'device_uuid' or 'device_serial' to 'mac_addr' in the unique_id
        entity_reg = er.async_get(hass)
        entities = er.async_entries_for_config_entry(entity_reg, entry.entry_id)

        client = api.VZugApi(
            URL(new_data[CONF_BASE_URL]), credentials=_credentials(new_data)
        )
        try:
            meta = await client.aggregate_meta()
            device = await client.get_device_status()
        except api.AuthenticationFailed:
            # keep what is migrated so setup can start reauth; the unique ids follow after it
            _LOGGER.warning(
                "appliance needs credentials, migrating unique ids after reauth"
            )
            hass.config_entries.async_update_entry(
                entry, data=new_data, version=2, minor_version=1
            )
            return True
        finally:
            await client.aclose()

        old_prefix = device.get("deviceUuid", "") or device.get("Serial", "")
        mac_addr = dr.format_mac(meta.mac_address)

        for entity in entities:
            # migrate unique_id_prefix from 'device_uuid' or 'device_serial' to 'mac_addr'
            if old_prefix not in entity.unique_id:
                continue

            new_uid = entity.unique_id.replace(old_prefix, mac_addr)
            _LOGGER.debug("migrate unique id '%s' to '%s'", entity.unique_id, new_uid)
            entity_reg.async_update_entity(entity.entity_id, new_unique_id=new_uid)

    hass.config_entries.async_update_entry(
        entry,
        data=new_data,
        version=2,
        minor_version=2,
    )

    _LOGGER.debug(
        "migration to version %s.%s successful",
        entry.version,
        entry.minor_version,
    )

    return True


def _credentials(data: Mapping[str, Any]) -> api.Credentials | None:
    """The stored credentials; entries set up without them store None for both."""
    username, password = data.get(CONF_USERNAME), data.get(CONF_PASSWORD)
    if username is None or password is None:
        return None
    return api.Credentials(username=username, password=password)

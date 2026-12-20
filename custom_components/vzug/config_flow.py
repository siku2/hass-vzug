"""Config flow for V-ZUG integration."""

import asyncio
import logging
from collections.abc import Iterator, Mapping
from ipaddress import IPv4Interface
from typing import Any, cast

import probatio
from homeassistant import config_entries
from homeassistant.components.network import async_get_adapters
from homeassistant.components.network.models import Adapter
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import CONF_BASE, CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import discovery_flow as df
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from yarl import URL

from . import api
from .api import provisioning
from .const import CONF_BASE_URL, DOMAIN

_LOGGER = logging.getLogger(__name__)

_DISCOVERY_TIMEOUT = 3.0

ABORT_FALSE_DISCOVERY = "false_discovery"
ABORT_WRONG_DEVICE = "wrong_device"
ABORT_DISCOVERY_FINISHED = "discovery_finished"

ERR_AUTH_FAILED = "auth_failed"
ERR_INVALID_HOST = "invalid_host"
ERR_CANNOT_CONNECT = "cannot_connect"
ERR_WIFI_CREDENTIALS = "wifi_credentials"
ERR_BLUETOOTH = "bluetooth_failed"

CONF_SSID = "ssid"


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for V-ZUG."""

    VERSION = 2
    MINOR_VERSION = 2

    def __init__(self) -> None:
        self._base_url: URL | None = None
        self._username: str | None = None
        self._password: str | None = None
        self._client: api.VZugApi | None = None
        self._meta: api.AggMeta | None = None
        # a new appliance found over Bluetooth, see 'async_step_bluetooth'
        self._ble_address: str | None = None
        self._ble_serial: str | None = None

    @callback
    def async_remove(self) -> None:
        """Close the connection to the appliance when the flow ends."""
        if self._client is not None:
            self.hass.async_create_task(self._client.aclose())

    def _set_client(self) -> None:
        assert self._base_url
        if self._client is not None:
            self.hass.async_create_task(self._client.aclose())
        if self._username is not None and self._password is not None:
            credentials = api.Credentials(
                username=self._username, password=self._password
            )
        else:
            credentials = None

        self._client = api.VZugApi(
            self._base_url,
            credentials=credentials,
        )

    # entry points

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="user", menu_options=["manual", "start_discovery"]
        )

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if (base_url := _parse_host(user_input[CONF_HOST])) is None:
                errors[CONF_HOST] = ERR_INVALID_HOST
            else:
                self._base_url = base_url
                if res := await self._check_device(
                    needs_confirmation=False, errors=errors
                ):
                    return res

        return self.async_show_form(
            step_id="manual",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_HOST): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address of an appliance that is set up already."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            if (base_url := _parse_host(user_input[CONF_HOST])) is None:
                errors[CONF_HOST] = ERR_INVALID_HOST
            else:
                self._base_url = base_url
                # the credentials stay, re-authentication changes those
                self._username = entry.data.get(CONF_USERNAME)
                self._password = entry.data.get(CONF_PASSWORD)
                self._set_client()
                assert self._client
                try:
                    meta = await self._client.aggregate_meta()
                except api.AuthenticationFailed:
                    errors[CONF_BASE] = ERR_AUTH_FAILED
                except Exception:
                    errors[CONF_BASE] = ERR_CANNOT_CONNECT
                else:
                    await self.async_set_unique_id(dr.format_mac(meta.mac_address))
                    self._abort_if_unique_id_mismatch(reason=ABORT_WRONG_DEVICE)
                    return self.async_update_reload_and_abort(
                        entry, data_updates={CONF_BASE_URL: str(base_url)}
                    )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema({probatio.Required(CONF_HOST): str}),
                {CONF_HOST: user_input[CONF_HOST] if user_input else _host_of(entry)},
            ),
            description_placeholders={"name": entry.title},
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """The appliance refused the stored credentials."""
        self._base_url = URL(entry_data[CONF_BASE_URL])
        self._username = entry_data.get(CONF_USERNAME)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._username = user_input[CONF_USERNAME]
            self._password = user_input[CONF_PASSWORD]
            self._set_client()
            assert self._client
            try:
                meta = await self._client.aggregate_meta()
            except api.AuthenticationFailed:
                errors[CONF_BASE] = ERR_AUTH_FAILED
            except Exception:
                errors[CONF_BASE] = ERR_CANNOT_CONNECT
            else:
                await self.async_set_unique_id(dr.format_mac(meta.mac_address))
                entry = self._get_reauth_entry()
                # entries from before 0.4.0 have no unique id to compare with
                if entry.unique_id is not None:
                    self._abort_if_unique_id_mismatch(reason=ABORT_WRONG_DEVICE)
                return self.async_update_reload_and_abort(
                    entry,
                    unique_id=self.unique_id,
                    data_updates={
                        CONF_USERNAME: self._username,
                        CONF_PASSWORD: self._password,
                    },
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self._auth_schema(),
            description_placeholders={"name": self._get_reauth_entry().title},
            errors=errors,
        )

    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        _LOGGER.debug("dhcp discovery: %s", discovery_info)
        self._base_url = URL(f"http://{discovery_info.ip}")

        await self.async_set_unique_id(dr.format_mac(discovery_info.macaddress))
        self._abort_if_unique_id_configured(
            updates={CONF_BASE_URL: str(self._base_url)}
        )

        if res := await self._check_device(needs_confirmation=True, errors={}):
            return res
        return self.async_abort(reason=ABORT_FALSE_DISCOVERY)

    async def async_step_start_discovery(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        adapters = await async_get_adapters(self.hass)
        results = await asyncio.gather(
            *(
                api.discovery.discover_list(interface, timeout=_DISCOVERY_TIMEOUT)
                for interface in _iter_adapter_interfaces(adapters)
            ),
            return_exceptions=True,
        )
        discoveries: set[api.discovery.DiscoveryInfo] = {
            d
            for group in results
            if not isinstance(group, BaseException)
            for d in group
        }
        for discovery in discoveries:
            df.async_create_flow(
                self.hass,
                DOMAIN,
                {"source": config_entries.SOURCE_DISCOVERY},
                discovery,
            )
        return self.async_abort(
            reason=ABORT_DISCOVERY_FINISHED,
            description_placeholders={"count": str(len(discoveries))},
        )

    async def async_step_discovery(self, discovery_info: Any) -> ConfigFlowResult:
        discovery_info = cast(api.discovery.DiscoveryInfo, discovery_info)
        _LOGGER.debug("setting up manually discovered device: %s", discovery_info)
        self._base_url = URL(f"http://{discovery_info.host}")

        if res := await self._check_device(needs_confirmation=True, errors={}):
            return res
        return self.async_abort(reason=ABORT_FALSE_DISCOVERY)

    async def async_step_bluetooth(self, discovery_info: Any) -> ConfigFlowResult:
        """An appliance in V-ZUG-Home mode advertising over Bluetooth.

        Configured appliances keep advertising, so those are recognised by their
        serial number and left alone.
        """
        serial = provisioning.serial_from_manufacturer_data(
            discovery_info.manufacturer_data.get(provisioning.MANUFACTURER_ID)
        )
        if serial is None:
            return self.async_abort(reason=ABORT_FALSE_DISCOVERY)
        await self.async_set_unique_id(f"ble-{serial}")
        self._abort_if_unique_id_configured()
        device_reg = dr.async_get(self.hass)
        devices = device_reg.async_get_devices(identifiers={(DOMAIN, serial)})
        for device in devices:
            # the Bluetooth address differs from the Wi-Fi one. Without it, HA shows
            # the appliance as a second device.
            connection = (
                dr.CONNECTION_BLUETOOTH,
                dr.format_mac(discovery_info.address),
            )
            if connection not in device.connections:
                try:
                    device_reg.async_update_device(
                        device.id, new_connections=device.connections | {connection}
                    )
                except dr.DeviceConnectionCollisionError:
                    _LOGGER.debug(
                        "Bluetooth address %s already belongs to another device",
                        discovery_info.address,
                    )
        if devices:
            return self.async_abort(reason="already_configured")

        self._ble_address = discovery_info.address
        self._ble_serial = serial
        self.context["title_placeholders"] = {"name": serial}
        return await self.async_step_wifi()

    async def async_step_wifi(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Put the appliance on Wi-Fi over Bluetooth, then set it up as usual."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                host = await self._provision(
                    user_input[CONF_SSID], user_input[CONF_PASSWORD]
                )
            except provisioning.WrongCredentials:
                errors[CONF_BASE] = ERR_WIFI_CREDENTIALS
            except Exception:
                _LOGGER.exception("Wi-Fi provisioning over Bluetooth failed")
                errors[CONF_BASE] = ERR_BLUETOOTH
            else:
                self._base_url = URL(f"http://{host}")
                if res := await self._check_device(
                    needs_confirmation=False, errors=errors
                ):
                    return res

        return self.async_show_form(
            step_id="wifi",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_SSID): str,
                    probatio.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            description_placeholders={"serial": self._ble_serial or ""},
            errors=errors,
        )

    async def _provision(self, ssid: str, password: str) -> str:
        # Bluetooth is optional ('after_dependencies'), appliances on the LAN don't
        # need it. Without it there is nothing to talk to the appliance with.
        if "bluetooth" not in self.hass.config.components:
            raise provisioning.ProvisioningError("Bluetooth isn't set up")
        # only needed here, and pulls in Home Assistant's Bluetooth stack
        from bleak import BleakClient
        from bleak_retry_connector import establish_connection
        from homeassistant.components import bluetooth

        assert self._ble_address
        device = bluetooth.async_ble_device_from_address(
            self.hass, self._ble_address, connectable=True
        )
        if device is None:
            raise provisioning.ProvisioningError("appliance out of Bluetooth range")
        client = await establish_connection(BleakClient, device, self._ble_serial or "")
        try:
            return await provisioning.provision(client, ssid, password)
        finally:
            await client.disconnect()

    async def _check_device(
        self, *, needs_confirmation: bool, errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        self._set_client()
        assert self._client

        try:
            self._meta = await self._client.aggregate_meta()
        except api.AuthenticationFailed:
            return await self.async_step_auth()
        except Exception:
            errors[CONF_BASE] = ERR_CANNOT_CONNECT
            return None

        await self.async_set_unique_id(
            dr.format_mac(self._meta.mac_address), raise_on_progress=needs_confirmation
        )
        self._abort_if_unique_id_configured(
            updates={CONF_BASE_URL: str(self._base_url)}
        )

        if needs_confirmation:
            return await self.async_step_confirm()
        return await self._create_entry()

    # authentication

    async def async_step_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._username = user_input[CONF_USERNAME]
            self._password = user_input[CONF_PASSWORD]
            self._set_client()
            assert self._client
            try:
                self._meta = await self._client.aggregate_meta()
            except api.AuthenticationFailed:
                errors[CONF_BASE] = ERR_AUTH_FAILED
            except Exception:
                errors[CONF_BASE] = ERR_CANNOT_CONNECT
            else:
                return await self._create_entry()

        return self.async_show_form(
            step_id="auth", data_schema=self._auth_schema(), errors=errors
        )

    def _auth_schema(self) -> probatio.Schema:
        return probatio.Schema(
            {
                probatio.Required(CONF_USERNAME, default=self._username): TextSelector(
                    TextSelectorConfig(autocomplete="username")
                ),
                probatio.Required(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(
                        type=TextSelectorType.PASSWORD,
                        autocomplete="current-password",
                    )
                ),
            }
        )

    # end

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return await self._create_entry()

        return self.async_show_form(step_id="confirm")

    async def _create_entry(self) -> ConfigFlowResult:
        assert self._base_url
        assert self._meta

        data = {
            CONF_USERNAME: self._username,
            CONF_PASSWORD: self._password,
            CONF_BASE_URL: str(self._base_url),
        }
        await self.async_set_unique_id(
            dr.format_mac(self._meta.mac_address), raise_on_progress=False
        )
        # an appliance that is set up already only gets its new address
        self._abort_if_unique_id_configured(
            updates={CONF_BASE_URL: str(self._base_url)}
        )

        _LOGGER.debug("creating entry")
        return self.async_create_entry(title=self._meta.create_unique_name(), data=data)


def _parse_host(host: str) -> URL | None:
    """'192.168.1.42', 'appliance.local' or a full URL; None if it isn't one."""
    host = host.strip()
    if "://" not in host:
        host = f"http://{host}"
    try:
        base_url = URL(host)
    except ValueError:
        return None
    if not base_url.host:
        return None
    return base_url


def _host_of(entry: config_entries.ConfigEntry) -> str:
    """The address to show for 'entry': the bare host, unless it needs more."""
    base_url = URL(entry.data[CONF_BASE_URL])
    if base_url.scheme == "http" and base_url.path in ("", "/") and base_url.host:
        return str(base_url).removeprefix("http://").rstrip("/")
    return str(base_url)


def _iter_adapter_interfaces(adapters: list[Adapter]) -> Iterator[IPv4Interface]:
    for adapter in adapters:
        if not adapter["enabled"]:
            continue
        for ip_info in adapter["ipv4"]:
            yield IPv4Interface(f"{ip_info['address']}/{ip_info['network_prefix']}")

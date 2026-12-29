import contextlib
import logging
from collections.abc import AsyncIterator
from datetime import datetime, timedelta

import yarl
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import api, zones
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

type VZugConfigEntry = ConfigEntry[Shared]
"""A config entry of this integration, its runtime_data is the appliance."""

type StateCoordinator = DataUpdateCoordinator[api.AggState]
# 'getDeviceStatus' wakes the appliance and it stays awake for ~20s afterwards, so
# polling it every 30s keeps the appliance awake around the clock. While a program
# runs it is awake anyway and polling is free; in standby we only ask the AI module
# for notifications, which doesn't disturb the appliance at all, and pay for a real
# status probe every few minutes to catch a program someone started by hand.
STATE_COORD_ACTIVE_INTERVAL = timedelta(seconds=30)
STATE_COORD_IDLE_INTERVAL = timedelta(seconds=60)
STATE_COORD_IDLE_PROBE_INTERVAL = timedelta(minutes=5)

type UpdateCoordinator = DataUpdateCoordinator[api.AggUpdateStatus]
UPDATE_COORD_IDLE_INTERVAL = timedelta(hours=6)
UPDATE_COORD_ACTIVE_INTERVAL = timedelta(seconds=5)
# an update run doesn't always end in one go: the status drops back to 'idle' when
# an installation fails, the update is still available, and the appliance retries
# on its own a few minutes later. Falling back to the idle interval right there
# leaves the entity showing the old version for up to 6 hours, so keep an eye on it
# for a while - but only as long as the update is still pending. This is kept in
# memory only, after a restart we are back on the idle interval.
UPDATE_COORD_SETTLE_INTERVAL = timedelta(minutes=1)
UPDATE_COORD_SETTLE_PERIOD = timedelta(minutes=30)

type ZoneCoordinator = DataUpdateCoordinator[zones.ZoneState]
# refrigerators are always awake, and the remaining time of a running SuperCool /
# timer is only interesting if it moves along
ZONE_COORD_INTERVAL = timedelta(seconds=30)
ZONE_MAX_STALE_UPDATES = 3
# a running kitchen timer gets an extra zone poll this long after it should have
# run out: the appliance rings until someone stops it, which can be well within
# ZONE_COORD_INTERVAL (#207)
TIMER_EXPIRY_MARGIN = timedelta(seconds=2)

type ProgramCoordinator = DataUpdateCoordinator[zones.ProgramState]
# 'getProgram' only tells which program is selected or running. It talks to the
# appliance itself, so it is polled no more often than the standby status probe: a
# program picked on the panel shows up within this interval, one picked through
# Home Assistant right away.
PROGRAM_COORD_INTERVAL = STATE_COORD_IDLE_PROBE_INTERVAL

type ConfigCoordinator = DataUpdateCoordinator[api.AggConfig]
# the config tree is a snapshot of the appliance's settings, so it barely ever
# changes on its own. Polling it every few minutes only widens the window for the
# transient failures this API is prone to, so it is refreshed on demand instead:
# whenever the appliance starts or finishes a program, and after every write.
CONFIG_COORD_INTERVAL = timedelta(hours=1)

# how many consecutive bad updates we cover by keeping the previous data around.
# the appliance answers '200 []' or fails outright when it's busy and that must not
# reach the entities, but the grace period has to be bounded so a genuine change
# (ex. the eco counters being reset) still gets through.
CONFIG_MAX_STALE_UPDATES = 3
STATE_MAX_STALE_UPDATES = 3


class Shared:
    """Everything about one appliance: its API client and its coordinators."""

    hass: HomeAssistant
    client: api.VZugApi

    state_coord: StateCoordinator
    update_coord: UpdateCoordinator
    config_coord: ConfigCoordinator
    zone_coord: ZoneCoordinator | None
    program_coord: ProgramCoordinator | None

    unique_id_prefix: str
    # the extra zone poll for a running kitchen timer, see '_watch_timer_expiry'
    _timer_expiry_unsub: CALLBACK_TYPE | None = None
    meta: api.AggMeta
    device_info: DeviceInfo

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: VZugConfigEntry,
        base_url: yarl.URL,
        credentials: api.Credentials | None,
    ) -> None:
        self.hass = hass
        self.config_entry = config_entry
        self.client = api.VZugApi(
            base_url,
            credentials=credentials,
        )
        # registered before the coordinators, so it runs after their shutdown
        config_entry.async_on_unload(self.client.aclose)

        self.state_coord = DataUpdateCoordinator(
            hass,
            _LOGGER,
            config_entry=self.config_entry,
            name="state",
            update_interval=STATE_COORD_ACTIVE_INTERVAL,
            update_method=self._fetch_state,
        )
        self.update_coord = DataUpdateCoordinator(
            hass,
            _LOGGER,
            config_entry=self.config_entry,
            name="update",
            update_interval=UPDATE_COORD_IDLE_INTERVAL,
            update_method=self._fetch_update,
        )
        self.config_coord = DataUpdateCoordinator(
            hass,
            _LOGGER,
            config_entry=self.config_entry,
            name="config",
            update_interval=CONFIG_COORD_INTERVAL,
            update_method=self._fetch_config,
        )

        # only created for appliances that report zones, see '_setup_zones'
        self.zone_coord = None
        self.zone_kinds: dict[str, zones.ZoneKind] = {}
        self.program_coord = None
        self._program_names: dict[int, str] = {}
        # the last V-ZUG-Home mode we raised or cleared the repair issue for
        self._zh_mode: int | None = None
        self._zone_modes: tuple[zones.Mode, ...] = ()
        self._zone_stale_count = 0
        # durations (hours) the SuperCool / SuperFreeze / PartyCooling switches use,
        # per (zone, key), set through their number entities
        self.boost_hours: dict[tuple[str, zones.TimedKey], float] = {}
        # the oven zone programs are selected in, None for dishwashers / washers
        self.program_zone: str | None = None
        # temperature (°C) and duration (s) to send with the next oven program
        self.program_settings: dict[zones.ProgramSettingKey, float] = {}
        # minutes the warming drawer runs when started, per zone
        self.warming_drawer_minutes: dict[str, float] = {}
        # delayed start (hours) sent with the next 'Send to appliance', 0 = none
        self.start_delay_hours = 0.0

        # the rest will be set on first refresh
        self.unique_id_prefix = ""
        self._first_refresh_done = False
        self._config_stale_count = 0
        self._eco_stale_count = 0
        self._device_active: bool | None = None
        self._last_device_probe: datetime | None = None
        self._last_notification: str | None = None
        self._last_update_activity: datetime | None = None

    async def async_config_entry_first_refresh(self) -> None:
        # the appliance may simply be switched off (some turn off completely after a
        # program). Fail fast and let HA retry the setup with its own backoff instead
        # of blocking startup with our retries, or ending up in 'setup failed' for good.
        try:
            async with detect_auth_failed():
                self.meta = await self.client.aggregate_meta(attempts=1)
        except ConfigEntryAuthFailed:
            raise
        except Exception as exc:
            # HA only logs the message, not the chained exception
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="cannot_reach",
                translation_placeholders={
                    "url": str(self.client.base_url),
                    "error": repr(exc),
                },
            ) from exc

        await self.state_coord.async_config_entry_first_refresh()
        await self.update_coord.async_config_entry_first_refresh()
        await self.config_coord.async_config_entry_first_refresh()
        await self._setup_zones()

        try:
            await self._post_first_refresh()
        except Exception as exc:
            _LOGGER.exception("init failed")
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="setup_failed",
                translation_placeholders={"error": repr(exc)},
            ) from exc

    async def _setup_zones(self) -> None:
        """Find out whether this appliance has zones, and which modes it knows.

        Dishwashers and washing machines answer 'getProgram' with a single entry
        without a zone, they get no zone coordinator at all.
        """
        try:
            raw_programs = await self.client.get_raw_programs(attempts=2)
        except Exception as exc:
            _LOGGER.debug("'getProgram' failed, assuming no zones: %r", exc)
            return
        if not zones.has_zones(raw_programs):
            await self._setup_programs()
            return

        supported: list[zones.Mode] = []
        for mode in zones.ALL_MODES:
            try:
                await self.client.get_cmd_value(mode, attempts=1)
            except Exception as exc:
                _LOGGER.debug("mode %s not supported: %r", mode, exc)
            else:
                supported.append(mode)
        self._zone_modes = tuple(supported)

        self.zone_coord = DataUpdateCoordinator(
            self.hass,
            _LOGGER,
            config_entry=self.config_entry,
            name="zones",
            update_interval=ZONE_COORD_INTERVAL,
            update_method=self._fetch_zones,
        )
        self.config_entry.async_on_unload(self._cancel_timer_expiry)
        await self.zone_coord.async_config_entry_first_refresh()
        self.zone_kinds = zones.zone_kinds(self.zone_coord.data.zones)

        # ovens and steamers also get a program to pick, for their cooking chamber
        for name, kind in self.zone_kinds.items():
            if kind is zones.ZoneKind.OVEN:
                self.program_zone = name
                await self._setup_programs()
                break

    async def _setup_programs(self) -> None:
        """Learn the names of the programs this appliance offers (dishwashers)."""
        try:
            program_ids = await self.client.get_all_program_ids()
        except Exception as exc:
            _LOGGER.debug("'getAllProgramIds' failed, no program select: %r", exc)
            return

        names: dict[int, str] = {}
        for program_id in program_ids:
            # programs the V-ZUG app knows get its name, translated whatever
            # language the appliance speaks, and save a request each (an oven
            # offers dozens). Only ask the appliance about the others.
            if known := zones.PROGRAMS.get(str(program_id), {}).get("key"):
                names[program_id] = known
                continue
            try:
                details = await self.client.get_program_details(program_id)
            except Exception as exc:
                _LOGGER.debug("no details for program %s: %r", program_id, exc)
                continue
            if name := details.get("name"):
                names[program_id] = name
        if not names:
            return

        self._program_names = names
        self.program_coord = DataUpdateCoordinator(
            self.hass,
            _LOGGER,
            config_entry=self.config_entry,
            name="programs",
            update_interval=PROGRAM_COORD_INTERVAL,
            update_method=self._fetch_programs,
        )
        await self.program_coord.async_config_entry_first_refresh()

    async def _fetch_programs(self) -> zones.ProgramState:
        previous = self.program_coord.data if self.program_coord else None
        try:
            async with detect_auth_failed():
                raw_programs = await self.client.get_raw_programs(attempts=2)
        except ConfigEntryAuthFailed:
            raise
        except Exception as exc:
            if previous is None:
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="update_failed",
                    translation_placeholders={"data": "program", "error": repr(exc)},
                ) from exc
            _LOGGER.debug("program update failed, keeping previous data: %r", exc)
            return previous
        return zones.ProgramState(
            names=self._program_names,
            current=zones.current_program(raw_programs, self.program_zone),
        )

    async def _fetch_zones(self) -> zones.ZoneState:
        previous = self.zone_coord.data if self.zone_coord else None
        try:
            async with detect_auth_failed():
                raw_programs = await self.client.get_raw_programs(attempts=2)
                modes = {
                    mode: await self.client.get_cmd_value(mode)
                    for mode in self._zone_modes
                }
            state = zones.ZoneState(zones=zones.index_zones(raw_programs), modes=modes)
            if not state.zones:
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="no_zones"
                )
        except ConfigEntryAuthFailed:
            raise
        except Exception as exc:
            if previous is None or self._zone_stale_count >= ZONE_MAX_STALE_UPDATES:
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="update_failed",
                    translation_placeholders={"data": "zone", "error": repr(exc)},
                ) from exc
            self._zone_stale_count += 1
            _LOGGER.debug(
                "zone update failed (%s/%s), keeping previous data: %r",
                self._zone_stale_count,
                ZONE_MAX_STALE_UPDATES,
                exc,
            )
            return previous

        self._zone_stale_count = 0
        self._watch_timer_expiry(state)
        return state

    def _watch_timer_expiry(self, state: zones.ZoneState) -> None:
        """Ask the zones again when a running kitchen timer runs out.

        Only if that is before the next regular poll, which does it anyway.
        """
        self._cancel_timer_expiry()
        left = [
            seconds
            for name, kind in zones.zone_kinds(state.zones).items()
            if kind is zones.ZoneKind.TIMER
            and isinstance(
                seconds := zones.value_field(state.zones[name], zones.TIMER_KEY, "act"),
                (int, float),
            )
            and seconds > 0
        ]
        if not left:
            return
        delay = min(left) + TIMER_EXPIRY_MARGIN.total_seconds()
        if delay >= ZONE_COORD_INTERVAL.total_seconds():
            return
        _LOGGER.debug(
            "kitchen timer runs out in %ss, polling the zones then", min(left)
        )
        self._timer_expiry_unsub = async_call_later(
            self.hass, delay, self._timer_expired
        )

    @callback
    def _timer_expired(self, _now: datetime) -> None:
        self._timer_expiry_unsub = None
        if self.zone_coord is not None:
            self.config_entry.async_create_background_task(
                self.hass,
                self.zone_coord.async_request_refresh(),
                "vzug zones after the kitchen timer",
            )

    @callback
    def _cancel_timer_expiry(self) -> None:
        if self._timer_expiry_unsub is not None:
            self._timer_expiry_unsub()
        self._timer_expiry_unsub = None

    async def _post_first_refresh(self) -> None:
        mac_addr = dr.format_mac(self.meta.mac_address)
        self.unique_id_prefix = mac_addr
        if not self.unique_id_prefix:
            _LOGGER.warning(
                "unable to determine unique id from device data: %s", self.meta
            )

        self.device_info = DeviceInfo(
            configuration_url=str(self.client.base_url),
            identifiers={(DOMAIN, self.meta.serial_number)},
            name=self.meta.create_name(),
            hw_version=self.update_coord.data.ai_fw_version.get("HW"),
            sw_version=self.update_coord.data.ai_fw_version.get("SW"),
            connections={(dr.CONNECTION_NETWORK_MAC, mac_addr)},
            model=self.meta.model_name,
        )

        self._first_refresh_done = True

    async def _fetch_state(self) -> api.AggState:
        previous = self.state_coord.data
        probe = self._device_probe_due()

        async with detect_auth_failed():
            try:
                state = await self.client.aggregate_state(
                    default_on_error=self._first_refresh_done,
                    include_device=probe,
                    include_eco=probe,
                )
            except api.AuthenticationFailed:
                raise
            except Exception as exc:
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="update_failed",
                    translation_placeholders={"data": "state", "error": repr(exc)},
                ) from exc

            if self._note_notifications(state.notifications) and not probe:
                # something happened at the appliance: a program finished, or a
                # timed one started. It is awake now anyway, so this costs nothing.
                _LOGGER.debug("new notification, fetching the full state")
                probe = True
                state = await self.client.aggregate_state(
                    default_on_error=self._first_refresh_done
                )
                self._refresh_config_later()

        if not probe:
            return self._carry_over(state, previous)

        self._last_device_probe = dt_util.utcnow()

        # an all-zero 'getEcoInfo' response is mapped to an empty EcoInfo, which would
        # put every eco sensor to 'unknown'. Keep the previous values for a while
        # instead - but not forever, the counters can legitimately be reset to 0.
        if not state.eco_info and previous is not None and previous.eco_info:
            if self._eco_stale_count < STATE_MAX_STALE_UPDATES:
                self._eco_stale_count += 1
                _LOGGER.debug(
                    "eco info is empty (%s/%s), keeping previous values",
                    self._eco_stale_count,
                    STATE_MAX_STALE_UPDATES,
                )
                state.eco_info = previous.eco_info
        else:
            self._eco_stale_count = 0

        self._track_activity(state.device)
        self._update_zh_mode_issue(state.zh_mode)
        self.state_coord.update_interval = (
            STATE_COORD_IDLE_INTERVAL
            if self._device_active is False
            else STATE_COORD_ACTIVE_INTERVAL
        )
        return state

    async def async_probe_device(self) -> None:
        """Bring everything up to date, waking the appliance if necessary.

        In standby the state updates deliberately leave the appliance alone and the
        config tree is only refreshed hourly, so neither a plain refresh nor waiting
        gets fresh data. This is the way to ask for it anyway. Both coordinators are
        included because the appliance is being woken either way, and a settings
        change made on its panel is exactly the kind of thing someone would press
        this for.
        """
        self._last_device_probe = None
        await self.state_coord.async_request_refresh()
        await self.config_coord.async_request_refresh()

    def _device_probe_due(self) -> bool:
        """Whether this poll may wake the appliance up."""
        if self._device_active is not False:
            # running, or we don't know yet - either way it isn't asleep
            return True
        if self._last_device_probe is None:
            return True
        age = dt_util.utcnow() - self._last_device_probe
        return age >= STATE_COORD_IDLE_PROBE_INTERVAL

    def _note_notifications(self, notifications: list[api.PushNotification]) -> bool:
        """Remember the most recent notification, reporting whether it is new."""
        try:
            latest = notifications[0]["date"]
        except LookupError:
            return False

        previous, self._last_notification = self._last_notification, latest
        return previous is not None and previous != latest

    def _refresh_config_later(self) -> None:
        """Refresh the config tree without holding up the current update."""
        self.config_entry.async_create_background_task(
            self.hass,
            self.config_coord.async_request_refresh(),
            "vzug config refresh",
        )

    def _carry_over(
        self, state: api.AggState, previous: api.AggState | None
    ) -> api.AggState:
        """Fill in the values we deliberately didn't ask for."""
        if previous is None:
            return state

        # 'device_fetched_at' has to travel with the device data: ProgramEnd computes
        # the finishing time as 'device_fetched_at + remaining', so a fresh timestamp
        # on stale data would push the countdown further out on every poll
        state.device = previous.device
        state.device_fetched_at = previous.device_fetched_at
        state.eco_info = previous.eco_info
        state.zh_mode = previous.zh_mode
        state.errors = previous.errors
        return state

    def _update_zh_mode_issue(self, zh_mode: int) -> None:
        """Raise a repair while V-ZUG-Home isn't set to allow remote control.

        0 = off, 1 = display only, 2 = operate and display. With 0 or 1 the
        appliance can be watched but refuses changes.
        """
        if zh_mode not in (0, 1, 2) or zh_mode == self._zh_mode:
            return  # unknown (the warm-up didn't run or failed), or no change
        self._zh_mode = zh_mode
        issue_id = f"zh_mode_{self.unique_id_prefix or self.meta.serial_number}"
        if zh_mode == 2:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="zh_mode",
            translation_placeholders={"name": self.meta.create_name()},
        )

    def _track_activity(self, device: api.DeviceStatus) -> None:
        """Refresh the config tree whenever the appliance starts or finishes."""
        inactive = device.get("Inactive")
        if inactive not in ("true", "false"):
            # unknown state, don't guess
            return

        active = inactive == "false"
        if self._device_active is not None and active != self._device_active:
            # the eco statistics in the config tree ('ecomXstatXtotal' and friends)
            # are updated when a program completes, and someone standing at the
            # appliance may have changed settings on its panel
            _LOGGER.debug("device activity changed to %s, refreshing config", active)
            self._refresh_config_later()
        self._device_active = active

    async def _fetch_update(self) -> api.AggUpdateStatus:
        previous = self.update_coord.data
        async with detect_auth_failed():
            data = await self.client.aggregate_update_status(
                supports_update_status=self.meta.supports_update_status(),
                supports_cloud_status=self.meta.supports_cloud_status(),
                default_on_error=True,  # we allow the update to fail because it's not essential
            )

        status = data.update.get("status")
        if status not in ("idle", None):
            self.note_update_activity()
            self.update_coord.update_interval = UPDATE_COORD_ACTIVE_INTERVAL
        elif not self._update_window_open():
            self.update_coord.update_interval = UPDATE_COORD_IDLE_INTERVAL
        elif status is None:
            # the request failed - the appliance always sends a status. That is to
            # be expected while it restarts into new firmware, so keep watching and
            # don't let the entity flip to 'no update' in the meantime
            self.update_coord.update_interval = UPDATE_COORD_SETTLE_INTERVAL
            return self._carry_over_update(data, previous)
        elif self._update_pending(data.update):
            self.update_coord.update_interval = UPDATE_COORD_SETTLE_INTERVAL
        else:
            # installed, or gone: nothing left to wait for
            self.update_coord.update_interval = UPDATE_COORD_IDLE_INTERVAL

        if self._update_window_open():
            # 'getFWVersion' can fail on its own just as well
            return self._carry_over_update(data, previous)
        return data

    def note_update_activity(self) -> None:
        """Remember that an update is running, or has just been requested."""
        self._last_update_activity = dt_util.utcnow()

    def _update_window_open(self) -> bool:
        """Whether an update was running or requested within the settle period."""
        if self._last_update_activity is None:
            return False
        age = dt_util.utcnow() - self._last_update_activity
        return age < UPDATE_COORD_SETTLE_PERIOD

    @staticmethod
    def _update_pending(update: api.UpdateStatus) -> bool:
        return bool(
            update.get("isAIUpdateAvailable") or update.get("isHHGUpdateAvailable")
        )

    @staticmethod
    def _carry_over_update(
        data: api.AggUpdateStatus, previous: api.AggUpdateStatus | None
    ) -> api.AggUpdateStatus:
        """Fill in the parts that came back empty with the previous ones."""
        if previous is None:
            return data
        update = data.update
        installed = data.ai_fw_version.get("SW")
        if not update and installed in (None, previous.ai_fw_version.get("SW")):
            # the previous status is only worth keeping while it still describes the
            # installed firmware. Right after the new one is up, it would still offer
            # the update that was just installed.
            update = previous.update
        return api.AggUpdateStatus(
            update=update,
            ai_fw_version=data.ai_fw_version or previous.ai_fw_version,
            hh_fw_version=data.hh_fw_version or previous.hh_fw_version,
            cloud_status=data.cloud_status or previous.cloud_status,
        )

    async def _fetch_config(self) -> api.AggConfig:
        previous = self.config_coord.data
        try:
            async with detect_auth_failed():
                config_tree = await self.client.aggregate_config()
            if not config_tree and previous:
                # the appliance answers '200 []' to 'getCategories' when it's busy.
                # An empty result is only believable if the previous one was empty too.
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="no_settings"
                )
        except ConfigEntryAuthFailed:
            raise
        except Exception as exc:
            # 'previous is None' means we never had a successful update, so there is
            # nothing to keep and the caller should see the failure
            if previous is None or self._config_stale_count >= CONFIG_MAX_STALE_UPDATES:
                raise
            self._config_stale_count += 1
            _LOGGER.debug(
                "config update failed (%s/%s), keeping previous data: %r",
                self._config_stale_count,
                CONFIG_MAX_STALE_UPDATES,
                exc,
            )
            return previous

        self._config_stale_count = 0
        return config_tree


@contextlib.asynccontextmanager
async def detect_auth_failed() -> AsyncIterator[None]:
    """Turn the API's authentication error into the one Home Assistant knows."""
    try:
        yield
    except api.AuthenticationFailed as err:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="auth_failed"
        ) from err

from typing import Any

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import api, zones
from .const import DOMAIN
from .coordinator import ProgramCoordinator, Shared, VZugConfigEntry
from .entity import (
    UserConfigEntity,
    VZugBaseEntity,
    VZugEntity,
    ZoneBaseEntity,
    user_config_entities,
    vzug_action,
    zone_unique_id,
)

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: VZugConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    shared = config_entry.runtime_data

    entities: list[ButtonEntity] = [RefreshNow(shared)]
    if shared.meta.supports_update_status():
        entities.append(CheckUpdate(shared))

    entities.extend(
        user_config_entities(
            shared,
            async_add_entities,
            lambda c: c.get("type") == "action",
            UserConfig,
        )
    )

    if shared.program_coord is not None:
        entities.append(SendProgram(shared))
        entities.append(StopProgram(shared))
        # never switch on a hob remotely
        if shared.meta.appliance_type is not api.ApplianceType.HOB:
            entities.append(StartProgram(shared))
    if shared.zone_coord is not None:
        for zone, kind in shared.zone_kinds.items():
            if kind.runs_programs:
                entities.append(StopZone(shared, zone=zone))
            if kind is zones.ZoneKind.TIMER and zones.TIMER_KEY in (
                shared.zone_coord.data.zones.get(zone) or {}
            ):
                entities.append(StopTimer(shared, zone=zone))
            if kind is zones.ZoneKind.WARMING_DRAWER and shared.client.hh_supports(
                (1, 5, 0)
            ):
                entities.append(StartWarmingDrawer(shared, zone=zone))

    async_add_entities(entities)


class StopProgram(VZugEntity[ProgramCoordinator], ButtonEntity):
    """'Stop' in the V-ZUG app: end the running or waiting program."""

    _attr_translation_key = "stop_program"

    def __init__(self, shared: Shared) -> None:
        assert shared.program_coord is not None
        super().__init__(shared, shared.program_coord, unique_id_suffix="stop-program")

    @vzug_action
    async def async_press(self) -> None:
        await self.shared.client.stop_program()
        await self.coordinator.async_request_refresh()


class StopZone(ZoneBaseEntity, ButtonEntity):
    """Stop the program of one zone (oven, warming drawer)."""

    def __init__(self, shared: Shared, *, zone: str) -> None:
        super().__init__(
            shared, zone=zone, unique_id_suffix=zone_unique_id(zone, "stop")
        )
        if self.zone_kind is zones.ZoneKind.WARMING_DRAWER:
            self._attr_translation_key = "stop_warming_drawer"
        else:
            self._attr_translation_key = "stop_program"

    @vzug_action
    async def async_press(self) -> None:
        await self.shared.client.stop_program(self.vzug_zone)
        await self.coordinator.async_request_refresh()


class StopTimer(ZoneBaseEntity, ButtonEntity):
    """Stop the kitchen timer, and silence its alarm once it rings.

    The appliance keeps ringing until someone stops the timer; the program's
    Stop doesn't reach it (#207).
    """

    _attr_translation_key = "stop_timer"

    def __init__(self, shared: Shared, *, zone: str) -> None:
        super().__init__(
            shared, zone=zone, unique_id_suffix=zone_unique_id(zone, "stop-timer")
        )

    @vzug_action
    async def async_press(self) -> None:
        await self._stop_timer()


class StartWarmingDrawer(ZoneBaseEntity, ButtonEntity):
    """Select the warming drawer for the set duration, as the V-ZUG app does."""

    _attr_translation_key = "start_warming_drawer"

    def __init__(self, shared: Shared, *, zone: str) -> None:
        super().__init__(
            shared, zone=zone, unique_id_suffix=zone_unique_id(zone, "start")
        )

    @vzug_action
    async def async_press(self) -> None:
        minutes = self.shared.warming_drawer_minutes.get(self.vzug_zone, 120)
        await self.shared.client.set_program_dto(
            {
                "id": zones.WARMING_DRAWER_PROGRAM,
                "zone": self.vzug_zone,
                "duration": int(minutes * 60),
                "status": "selected",
            }
        )
        await self.coordinator.async_request_refresh()


class SendProgram(VZugEntity[ProgramCoordinator], ButtonEntity):
    """'Send to appliance' in the V-ZUG app: transfer the selected program.

    The appliance starts it once its door is closed. There is no way to start a
    program remotely without that, the appliance insists on it.
    """

    _attr_translation_key = "send_program"

    def __init__(self, shared: Shared) -> None:
        assert shared.program_coord is not None
        super().__init__(shared, shared.program_coord, unique_id_suffix="send-program")

    @vzug_action
    async def async_press(self) -> None:
        # the selection might have been changed on the panel since the last poll
        await self.coordinator.async_refresh()
        current = self.coordinator.data.current
        if current is None or not isinstance(current.get("id"), int):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="select_program_first"
            )
        options: dict[str, Any] = dict(zones.program_options(current))
        delay = zones.start_delay_seconds(current, self.shared.start_delay_hours)
        if delay:
            options[zones.START_DELAY_KEY] = delay
        if zone := getattr(self.shared, "program_zone", None):
            # like the V-ZUG app, an oven doesn't take a new program while one runs
            if current.get("status") in ("active", "timed"):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="stop_program_first"
                )
            options["zone"] = zone
            options.update(
                zones.program_settings(current, self.shared.program_settings)
            )
        await self.shared.client.set_program(current["id"], options)
        # a delay applies to this one program, the next one starts right away again
        self.shared.start_delay_hours = 0.0
        await self.coordinator.async_request_refresh()


class StartProgram(VZugEntity[ProgramCoordinator], ButtonEntity):
    """Experimental: start the selected program remotely.

    The V-ZUG app never does this, it leaves starting to someone at the
    appliance, and appliances may well refuse. Disabled by default: enable it
    only if you accept an oven or dishwasher starting without anyone there.
    """

    _attr_translation_key = "start_program"
    _attr_entity_registry_enabled_default = False

    def __init__(self, shared: Shared) -> None:
        assert shared.program_coord is not None
        super().__init__(shared, shared.program_coord, unique_id_suffix="start-program")

    @vzug_action
    async def async_press(self) -> None:
        dto: dict[str, Any] = {"status": "active"}
        if zone := getattr(self.shared, "program_zone", None):
            dto["zone"] = zone
        await self.shared.client.set_program_dto(dto)
        await self.coordinator.async_request_refresh()


class RefreshNow(VZugBaseEntity, ButtonEntity):
    """Bring every value up to date right now, waking the appliance if necessary.

    While the appliance is in standby the state updates only talk to the AI module
    so it can stay asleep, and the config tree is only read hourly. Both are a
    deliberate trade-off, and this is the way out of it: for someone who just
    changed a setting on the appliance's panel, or for an automation that knows
    better than the integration does - a smart plug reporting power draw, a door
    contact, a motion sensor in the laundry room.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "refresh_now"

    def __init__(self, shared: Shared) -> None:
        super().__init__(shared, unique_id_suffix="refresh-now")

    @vzug_action
    async def async_press(self) -> None:
        await self.shared.async_probe_device()


class CheckUpdate(VZugBaseEntity, ButtonEntity):
    _attr_device_class = ButtonDeviceClass.UPDATE
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "check_update"

    def __init__(self, shared: Shared) -> None:
        super().__init__(shared, unique_id_suffix="check-update")

    @vzug_action
    async def async_press(self) -> None:
        await self.shared.client.check_for_updates()
        await self.shared.update_coord.async_request_refresh()


class UserConfig(ButtonEntity, UserConfigEntity):
    @vzug_action
    async def async_press(self) -> None:
        await self.shared.client.do_command_action(self.vzug_command_key)

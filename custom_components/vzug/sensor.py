import dataclasses
import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar, Literal, get_args

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType

from . import api, zones
from .coordinator import (
    ProgramCoordinator,
    Shared,
    StateCoordinator,
    UpdateCoordinator,
    VZugConfigEntry,
)
from .entity import (
    UserConfigEntity,
    VZugEntity,
    ZoneBaseEntity,
    ZoneEntity,
    user_config_entities,
    zone_unique_id,
)
from .helpers import strip_icons
from .translation import TranslationKey

# https://developers.home-assistant.io/docs/core/entity/sensor/


@dataclasses.dataclass(frozen=True, kw_only=True)
class EcoDescription(SensorEntityDescription):
    """A value from 'getEcoInfo'. 'key' is part of the unique ID."""

    translation_key: TranslationKey
    category: Literal["water", "energy"]
    field: Literal["total", "program", "average", "lastMonth", "lastYear"]


_ECO_SENSORS: list[EcoDescription] = [
    EcoDescription(
        key="water_total",
        category="water",
        field="total",
        device_class=SensorDeviceClass.WATER,
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="L",
        state_class=SensorStateClass.TOTAL,
        translation_key="water_total",
    ),
    EcoDescription(
        key="water_program",
        category="water",
        field="program",
        device_class=SensorDeviceClass.WATER,
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="L",
        state_class=SensorStateClass.TOTAL,
        translation_key="water_program",
    ),
    EcoDescription(
        key="energy_total",
        category="energy",
        field="total",
        device_class=SensorDeviceClass.ENERGY,
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="kWh",
        state_class=SensorStateClass.TOTAL,
        translation_key="energy_total",
    ),
    EcoDescription(
        key="energy_program",
        category="energy",
        field="program",
        device_class=SensorDeviceClass.ENERGY,
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="kWh",
        state_class=SensorStateClass.TOTAL,
        translation_key="energy_program",
    ),
    EcoDescription(
        key="energy_last_month",
        category="energy",
        field="lastMonth",
        device_class=SensorDeviceClass.ENERGY,
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="kWh",
        state_class=SensorStateClass.TOTAL,
        translation_key="energy_last_month",
    ),
    EcoDescription(
        key="energy_last_year",
        category="energy",
        field="lastYear",
        device_class=SensorDeviceClass.ENERGY,
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="kWh",
        state_class=SensorStateClass.TOTAL,
        translation_key="energy_last_year",
    ),
    EcoDescription(
        # This is tricky, because it is not really a measurement, but calculated by the device.
        # But HomeAssistant does not like that combination. It prevents SensorDeviceClass.WATER with SensorStateClass.MEASUREMENT
        # Therefore we do not set the device class here.
        key="water_average",
        category="water",
        field="average",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="L",
        state_class=SensorStateClass.MEASUREMENT,
        translation_key="water_average",
    ),
    EcoDescription(
        # This is tricky, because it is not really a measurement, but calculated by the device.
        # But HomeAssistant does not like that combination. It prevents SensorDeviceClass.ENERGY with SensorStateClass.MEASUREMENT
        # Therefore we do not set the device class here.
        key="energy_average",
        category="energy",
        field="average",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="kWh",
        state_class=SensorStateClass.MEASUREMENT,
        translation_key="energy_average",
    ),
]


PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: VZugConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    shared = config_entry.runtime_data

    entities: list[SensorEntity] = [
        Program(shared),
        ProgramEnd(shared),
        ProgramEndRaw(shared),
        Status(shared),
        LastNotification(shared),
        LastSeen(shared),
    ]
    if shared.client.hh_supports((1, 2, 0)):
        entities.append(ZhMode(shared))
    if shared.meta.supports_cloud_status():
        entities.append(CloudStatus(shared))
    if shared.program_coord is not None:
        entities.extend(
            MainProgramInfo(shared, kind=kind) for kind in ProgramInfoBase.KINDS
        )

    entities.extend(
        user_config_entities(
            shared,
            async_add_entities,
            lambda c: c.get("type") == "status",
            UserConfigSensor,
        )
    )

    eco_info = shared.state_coord.data.eco_info
    for desc in _ECO_SENSORS:
        metric = eco_info.get(desc.category)
        if metric is None:
            continue
        if desc.field in ("lastMonth", "lastYear") and desc.field not in metric:
            continue
        entities.append(Eco(shared, desc))
    for index in range(len(api.door_openings(eco_info))):
        entities.extend(
            cls(shared, index=index, period=period)
            for cls in (DoorOpenings, DoorOpenDuration)
            for period in DoorOpenings.PERIODS
        )
    if shared.program_coord is not None:
        entities.extend(
            ProgramValue(shared, key=key)
            for key in zones.PROGRAM_VALUES.get(shared.meta.appliance_type, ())
        )

    entities.extend(_zone_entities(shared))
    async_add_entities(entities)


def _zone_entities(shared: Shared) -> list[SensorEntity]:
    if shared.zone_coord is None:
        return []
    data = shared.zone_coord.data
    entities: list[SensorEntity] = []
    for key in zones.BOOST_KEYS:
        entities.extend(
            TimeLeft(shared, zone=zone, key=key)
            for zone in zones.zones_with(data.zones, key)
        )
    if party_zones := zones.zones_with(data.zones, zones.PARTY_KEY):
        entities.append(TimeLeft(shared, zone=party_zones[0], key=zones.PARTY_KEY))
    entities.extend(
        ModeSensor(shared, mode=mode)
        for mode in zones.SENSOR_MODES
        if mode in data.modes
    )
    # zones running programs (ovens, warming drawers, hobs); a fridge zone is
    # always 'active' and has no end
    for zone, zone_kind in shared.zone_kinds.items():
        if not zone_kind.runs_programs:
            continue
        entities.extend(
            ZoneProgramInfo(shared, zone=zone, kind=kind)
            for kind in ProgramInfoBase.KINDS
        )
        if zone_kind is zones.ZoneKind.HOB:
            entities.append(HobLevel(shared, zone=zone))
        if zone_kind is zones.ZoneKind.OVEN:
            entities.extend(
                OvenValue(shared, zone=zone, key=key, field=field)
                for key, field in OvenValue.VALUES
            )
    return entities


class HobLevel(ZoneEntity, SensorEntity):
    """Power level of a hob zone, in steps of 0.5. Read only."""

    _attr_translation_key = "hob_level"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, shared: Shared, *, zone: str) -> None:
        super().__init__(shared, zone=zone, key="level")
        self._attr_translation_placeholders = {"zone": zones.hob_zone_letter(zone)}

    @property
    def native_value(self) -> StateType:
        return _state(zones.value(self.zone_data, self.vzug_key))


class OvenValue(ZoneEntity, SensorEntity):
    """A reading of the cooking chamber. Values only show while a program runs."""

    VALUES: ClassVar[dict[tuple[str, zones.Field], TranslationKey]] = {
        ("temp", "act"): "cavity_temperature",
        ("temp", "set"): "cavity_target_temperature",
        ("probetemp", "act"): "probe_temperature",
        ("probetemp", "set"): "probe_target_temperature",
        ("preheatStatus", "act"): "preheat_status",
        ("doorStatus", "act"): "door_status",
    }

    def __init__(
        self, shared: Shared, *, zone: str, key: str, field: zones.Field
    ) -> None:
        super().__init__(
            shared,
            zone=zone,
            key=key,
            unique_id_suffix=zone_unique_id(zone, f"{key}-{field}"),
        )
        self.vzug_field = field
        self._attr_translation_key = self.VALUES[(key, field)]
        if key in ("temp", "probetemp"):
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
            self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> StateType:
        return _state(zones.value_field(self.zone_data, self.vzug_key, self.vzug_field))


type ProgramInfoKind = Literal[
    "program_state", "program_end_time", "program_start_time"
]


class ProgramInfoBase(SensorEntity):
    """State, end or start of a program, from 'getProgram'."""

    KINDS: ClassVar[tuple[ProgramInfoKind, ...]] = get_args(ProgramInfoKind.__value__)
    vzug_kind: ProgramInfoKind

    def _set_kind(self, kind: ProgramInfoKind) -> None:
        self.vzug_kind = kind
        if kind == "program_state":
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = list(zones.PROGRAM_STATES)
        else:
            self._attr_device_class = SensorDeviceClass.TIMESTAMP

    def _value(
        self,
        program: Mapping[str, Any] | None,
        fetched_at: datetime,
        *,
        default_status: str | None = None,
    ) -> str | datetime | None:
        if self.vzug_kind == "program_state":
            status = (program or {}).get("status", default_status)
            return status if status in zones.PROGRAM_STATES else None
        if self.vzug_kind == "program_end_time":
            return zones.end_time(program, fetched_at)
        return zones.start_time(program, fetched_at)


class ZoneProgramInfo(ZoneBaseEntity, ProgramInfoBase):
    """The program of one zone (oven, warming drawer, hob)."""

    ZONE_KEYS: ClassVar[dict[ProgramInfoKind, dict[zones.ZoneKind, TranslationKey]]] = {
        "program_state": {
            zones.ZoneKind.OVEN: "program_state_oven",
            zones.ZoneKind.WARMING_DRAWER: "program_state_warming_drawer",
            zones.ZoneKind.HOB: "program_state_hob",
        },
        "program_end_time": {
            zones.ZoneKind.OVEN: "program_end_time_oven",
            zones.ZoneKind.WARMING_DRAWER: "program_end_time_warming_drawer",
            zones.ZoneKind.HOB: "program_end_time_hob",
        },
        "program_start_time": {
            zones.ZoneKind.OVEN: "program_start_time_oven",
            zones.ZoneKind.WARMING_DRAWER: "program_start_time_warming_drawer",
            zones.ZoneKind.HOB: "program_start_time_hob",
        },
    }

    def __init__(self, shared: Shared, *, zone: str, kind: ProgramInfoKind) -> None:
        super().__init__(shared, zone=zone, unique_id_suffix=f"program-{zone}-{kind}")
        self._set_kind(kind)
        self._name_after_zone(
            self.ZONE_KEYS[kind], zone, kind.replace("_", " ").capitalize()
        )
        if kind == "program_state" and self._attr_translation_key is None:
            # no translation to take the icon from, see icons.json
            self._attr_icon = "mdi:state-machine"

    @property
    def native_value(self) -> str | datetime | None:
        data: zones.ZoneState | None = self.coordinator.data
        if data is None:
            return None
        return self._value(self.zone_data, data.fetched_at)


class MainProgramInfo(VZugEntity[ProgramCoordinator], ProgramInfoBase):
    """The program of an appliance without zones (dishwasher, washer)."""

    def __init__(self, shared: Shared, *, kind: ProgramInfoKind) -> None:
        assert shared.program_coord is not None
        super().__init__(
            shared, shared.program_coord, unique_id_suffix=f"program-main-{kind}"
        )
        self._set_kind(kind)
        self._attr_translation_key = kind

    @property
    def native_value(self) -> str | datetime | None:
        data: zones.ProgramState | None = self.coordinator.data
        if data is None:
            return None
        # the program coordinator only keeps a program while one is selected
        return self._value(data.current, data.fetched_at, default_status="idle")


class TimeLeft(ZoneEntity[zones.TimedKey], SensorEntity):
    """Minutes left of a running SuperCool / SuperFreeze / PartyCooling, else 0."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES

    KEYS: ClassVar[dict[zones.TimedKey, TranslationKey]] = {
        "superCool": "time_left_super_cool",
        "superFreeze": "time_left_super_freeze",
        "partyCooling": "time_left_party_cooling",
    }

    def __init__(self, shared: Shared, *, zone: str, key: zones.TimedKey) -> None:
        super().__init__(
            shared,
            zone=zone,
            key=key,
            unique_id_suffix=zone_unique_id(zone, f"{key}-left"),
        )
        self._attr_translation_key = self.KEYS[key]

    @property
    def native_value(self) -> int:
        left = zones.remaining_seconds(self.zone_data, self.vzug_key)
        return -(-left // 60) if left else 0


class ModeSensor(ZoneEntity[zones.SensorMode], SensorEntity):
    """A 'cmd' mode we only show, ex. Sabbath: switching it on turns off the
    appliance's alarms and buttons, which is not something to do remotely."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["on", "off"]

    KEYS: ClassVar[dict[zones.SensorMode, TranslationKey]] = {
        "SabbatMode": "sabbath_mode",
    }

    def __init__(self, shared: Shared, *, mode: zones.SensorMode) -> None:
        super().__init__(shared, zone="", key=mode)
        self._attr_translation_key = self.KEYS[mode]

    @property
    def native_value(self) -> str | None:
        on = zones.mode_is_on(self.coordinator.data.modes.get(self.vzug_key))
        return None if on is None else ("on" if on else "off")


class StateBase(SensorEntity, VZugEntity[StateCoordinator]):
    def __init__(self, shared: Shared, *, unique_id_suffix: str) -> None:
        super().__init__(shared, shared.state_coord, unique_id_suffix=unique_id_suffix)


class Program(StateBase):
    _attr_translation_key = "program"

    def __init__(self, shared: Shared) -> None:
        super().__init__(shared, unique_id_suffix="sensor-program")

    @property
    def native_value(self) -> StateType | date | datetime | Decimal:
        device = self.coordinator.data.device
        if program := device.get("Program"):
            return program
        if device.get("Inactive") == "true":
            return "standby"
        return "active"


class ProgramEndRaw(StateBase):
    # annotated, or mypy narrows it to this literal and 'ProgramEnd' can't override it
    _attr_translation_key: TranslationKey | None = "program_end_raw"
    _attr_entity_category: EntityCategory | None = EntityCategory.DIAGNOSTIC
    # 'Program end' shows the same as a timestamp
    _attr_entity_registry_enabled_default = False

    def __init__(
        self, shared: Shared, *, unique_id_suffix: str = "sensor-program_end_raw"
    ) -> None:
        super().__init__(shared, unique_id_suffix=unique_id_suffix)

    @property
    def vzug_program_end(self) -> api.DeviceStatusProgramEnd:
        try:
            return self.coordinator.data.device["ProgramEnd"]
        except LookupError:
            return api.DeviceStatusProgramEnd()

    @property
    def native_value(self) -> StateType | date | datetime | Decimal:
        return self.vzug_program_end.get("End")

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        return {"type": self.vzug_program_end.get("EndType")}


_RE_END_DURATON = re.compile(r"(?P<hours>\d+)[h](?P<minutes>\d+)", re.IGNORECASE)


class ProgramEnd(ProgramEndRaw):
    _attr_translation_key = "program_end"
    _attr_entity_category = None
    _attr_entity_registry_enabled_default = True
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, shared: Shared) -> None:
        super().__init__(shared, unique_id_suffix="sensor-program_end")
        self.__end_at: datetime | None = None

    @property
    def vzug_program_duration_left(self) -> timedelta | None:
        end = self.vzug_program_end.get("End", "")
        re_match = _RE_END_DURATON.match(end)
        if not re_match:
            return None

        return timedelta(
            hours=int(re_match.group("hours")),
            minutes=int(re_match.group("minutes")),
        )

    @property
    def vzug_program_end_at(self) -> datetime | None:
        remaining = self.vzug_program_duration_left
        if not remaining:
            return None
        end_at = self.coordinator.data.device_fetched_at + remaining
        # subtract sub-minute because we don't have it anyways
        return end_at - timedelta(
            seconds=end_at.second, microseconds=end_at.microsecond
        )

    @property
    def native_value(self) -> StateType | date | datetime | Decimal:
        return self.__end_at

    @callback
    def _handle_coordinator_update(self) -> None:
        end_at = self.vzug_program_end_at
        if end_at is None:
            self.__end_at = None
        elif self.__end_at is None:
            self.__end_at = end_at
        else:
            # neither is None, only update if more than 10 minutes apart
            if abs(end_at - self.__end_at) > timedelta(minutes=10):
                self.__end_at = end_at

        self.async_write_ha_state()


class Status(StateBase):
    _attr_translation_key = "status"

    def __init__(self, shared: Shared) -> None:
        super().__init__(shared, unique_id_suffix="sensor-status")

    @property
    def native_value(self) -> StateType | date | datetime | Decimal:
        # 'or None' so we don't display empty strings
        return self.coordinator.data.device.get("Status") or None


class Eco(StateBase):
    entity_description: EcoDescription

    def __init__(self, shared: Shared, desc: EcoDescription) -> None:
        super().__init__(shared, unique_id_suffix=f"sensor-{desc.key}")
        self.entity_description = desc

    @property
    def native_value(self) -> StateType | date | datetime | Decimal:
        metric = self.coordinator.data.eco_info.get(self.entity_description.category)
        return _state((metric or {}).get(self.entity_description.field))


class LastSeen(StateBase):
    """When the appliance last answered, kept while it is gone."""

    _attr_translation_key = "last_seen"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, shared: Shared) -> None:
        super().__init__(shared, unique_id_suffix="sensor-last_seen")

    @property
    def available(self) -> bool:
        return self.shared.last_seen is not None

    @property
    def native_value(self) -> datetime | None:
        return self.shared.last_seen


class LastNotification(StateBase):
    _attr_translation_key = "last_notification"

    def __init__(self, shared: Shared) -> None:
        super().__init__(shared, unique_id_suffix="sensor-last_notification")

    @property
    def native_value(self) -> StateType | date | datetime | Decimal:
        try:
            return self.coordinator.data.notifications[0]["message"]
        except LookupError:
            return None

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        try:
            last_notification_date = self.coordinator.data.notifications[0]["date"]
        except LookupError:
            last_notification_date = None

        return {"timestamp": last_notification_date}


class UserConfigSensor(SensorEntity, UserConfigEntity):
    @property
    def native_value(self) -> StateType | date | datetime | Decimal:
        value = self.vzug_command.get("value")
        return strip_icons(value) if isinstance(value, str) else value


class ZhMode(StateBase):
    """The appliance's V-ZUG-Home setting, which decides whether it takes orders."""

    _attr_translation_key = "zh_mode"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["off", "display", "operate"]

    def __init__(self, shared: Shared) -> None:
        super().__init__(shared, unique_id_suffix="sensor-zh_mode")

    @property
    def native_value(self) -> str | None:
        mode = self.coordinator.data.zh_mode
        return self._attr_options[mode] if mode in (0, 1, 2) else None


class CloudStatus(SensorEntity, VZugEntity[UpdateCoordinator]):
    """Connection to the V-ZUG cloud, '/ai getCloudStatus'."""

    _attr_translation_key = "cloud_status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, shared: Shared) -> None:
        super().__init__(
            shared, shared.update_coord, unique_id_suffix="sensor-cloud_status"
        )

    @property
    def native_value(self) -> str | None:
        cloud = self.coordinator.data.cloud_status
        if not cloud:
            return None
        return cloud.get("status") if cloud.get("enabled", True) else "disabled"

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        cloud = self.coordinator.data.cloud_status
        return {key: cloud.get(key) for key in ("enabled", "claimed")}


class DoorOpenings(StateBase):
    """How often a refrigerator door was opened, from 'getEcoInfo'."""

    PERIODS: tuple[api.DoorOpeningPeriod, ...] = (
        "today",
        "sevenDayAverage",
        "thirtyDayAverage",
    )
    _vzug_unique_id = "door-openings"
    KEYS: ClassVar[dict[api.DoorOpeningPeriod, TranslationKey]] = {
        "today": "door_openings_today",
        "sevenDayAverage": "door_openings_seven_day_average",
        "thirtyDayAverage": "door_openings_thirty_day_average",
    }
    _vzug_field: Literal["amount", "duration"] = "amount"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self, shared: Shared, *, index: int, period: api.DoorOpeningPeriod
    ) -> None:
        super().__init__(
            shared, unique_id_suffix=f"sensor-{self._vzug_unique_id}-{index}-{period}"
        )
        self._attr_translation_key = self.KEYS[period]
        self.vzug_index = index
        self.vzug_period = period
        self._attr_translation_placeholders = {"door": str(index + 1)}
        # today's value is the interesting one, the averages are for statistics
        self._attr_entity_registry_enabled_default = period == "today"

    @property
    def vzug_stats(self) -> api.DoorOpeningStats:
        try:
            door = api.door_openings(self.coordinator.data.eco_info)[self.vzug_index]
            return door[self.vzug_period]
        except LookupError, TypeError:
            return api.DoorOpeningStats()

    @property
    def native_value(self) -> StateType:
        return _state(self.vzug_stats.get(self._vzug_field))


class DoorOpenDuration(DoorOpenings):
    """How long a refrigerator door was open, from 'getEcoInfo'."""

    _vzug_unique_id = "door-open-duration"
    KEYS: ClassVar[dict[api.DoorOpeningPeriod, TranslationKey]] = {
        "today": "door_open_duration_today",
        "sevenDayAverage": "door_open_duration_seven_day_average",
        "thirtyDayAverage": "door_open_duration_thirty_day_average",
    }
    _vzug_field = "duration"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_suggested_unit_of_measurement = UnitOfTime.MINUTES
    _attr_suggested_display_precision = 1


class ProgramValue(VZugEntity[ProgramCoordinator], SensorEntity):
    """A reading of the selected program, ex. an OptiDos tray's fill level."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    KEYS: ClassVar[dict[zones.ProgramValueKey, TranslationKey]] = {
        "fillLevelA": "fill_level_a",
        "fillLevelB": "fill_level_b",
        "optidosLevelA": "optidos_level_a",
        "optidosLevelB": "optidos_level_b",
    }

    def __init__(self, shared: Shared, *, key: zones.ProgramValueKey) -> None:
        assert shared.program_coord is not None
        super().__init__(
            shared, shared.program_coord, unique_id_suffix=f"program-value-{key}"
        )
        self.vzug_key = key
        self._attr_translation_key = self.KEYS[key]

    @property
    def native_value(self) -> StateType:
        current = self.coordinator.data.current if self.coordinator.data else None
        value = zones.value(current, self.vzug_key)
        return value if isinstance(value, (str, int, float)) else None


def _state(value: Any) -> StateType:
    """'value' if Home Assistant can show it as a state, else None."""
    return value if isinstance(value, (str, int, float)) else None

"""Support for Orbit BHyve sensors."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Self

from homeassistant.components.sensor import SensorEntity, SensorEntityDescription
from homeassistant.components.sensor.const import SensorDeviceClass, SensorStateClass
from homeassistant.const import (
    ATTR_BATTERY_LEVEL,
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfTemperature,
    UnitOfVolume,
    UnitOfVolumeFlowRate,
)
from homeassistant.core import callback
from homeassistant.helpers.icon import icon_for_battery_level
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.util import dt as dt_util

from . import BHyveCoordinatorEntity
from .const import (
    DEVICE_FLOOD,
    DEVICE_SPRINKLER,
    DOMAIN,
)
from .util import next_watering, orbit_time_to_local_time

if TYPE_CHECKING:
    from collections.abc import Iterator

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import BHyveDataUpdateCoordinator
    from .pybhyve.typings import BHyveDevice

_LOGGER = logging.getLogger(__name__)

ATTR_BUDGET = "budget"
ATTR_CONSUMPTION_GALLONS = "consumption_gallons"
ATTR_CONSUMPTION_LITRES = "consumption_litres"
ATTR_IRRIGATION = "irrigation"
ATTR_PROGRAM = "program"
ATTR_PROGRAM_NAME = "program_name"
ATTR_RUN_TIME = "run_time"
ATTR_NEXT_START_PROGRAMS = "programs"
ATTR_START_TIME = "start_time"
ATTR_STATUS = "status"


def _parse_battery_level(battery_data: dict) -> int:
    """
    Parse battery level data and return as percentage.

    If the 'percent' attribute is present in the battery data, it is used.
    Otherwise, if the 'mv' attribute is present, the battery level is
    calculated as a percentage based on millivolts, assuming 2x1.5V AA
    batteries. Note that AA batteries can range from 1.2V to 1.7V depending
    on their chemistry, so the calculation may not be accurate for all types.

    Args:
    ----
    battery_data (dict): A dictionary containing the battery data.

    Returns:
    -------
    int: The battery level as a percentage.

    """
    if not isinstance(battery_data, dict):
        _LOGGER.warning("Unexpected battery data, returning 0: %s", battery_data)
        return 0

    battery_level = battery_data.get("percent", 0)
    if "mv" in battery_data and "percent" not in battery_data:
        battery_level = min(battery_data.get("mv", 0) / 3000 * 100, 100)
    return int(battery_level)


@dataclass(frozen=True, kw_only=True)
class BHyveSensorEntityDescription(SensorEntityDescription):
    """Describes BHyve sensor entity."""

    unique_id_suffix: str
    name: str = ""
    # Callable that takes device_data and returns value
    value_fn: Any = None
    # Callable that takes device_data and returns attributes
    attributes_fn: Any = None
    # Callable that takes device_data and native_value, returns icon
    icon_fn: Any = None
    # Callable that takes device_data and native_value, returns bool
    available_fn: Any = None
    # Pass the device's timer programs to value_fn and attributes_fn as well
    uses_programs: bool = False


SENSOR_TYPES_SPRINKLER: tuple[BHyveSensorEntityDescription, ...] = (
    BHyveSensorEntityDescription(
        key="state",
        translation_key="state",
        name="State",
        icon="mdi:information",
        unique_id_suffix="state",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.get("status", {}).get("run_mode"),
    ),
    BHyveSensorEntityDescription(
        key="next_watering",
        translation_key="next_watering",
        name="Next watering",
        unique_id_suffix="next_watering",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:sprinkler-variant",
        uses_programs=True,
        value_fn=lambda data, programs: (
            nxt[0] if (nxt := next_watering(data, programs)) else None
        ),
        attributes_fn=lambda data, programs: (
            {ATTR_NEXT_START_PROGRAMS: nxt[1]}
            if (nxt := next_watering(data, programs)) and nxt[1]
            else {}
        ),
    ),
)

SENSOR_TYPES_FLOOD: tuple[BHyveSensorEntityDescription, ...] = (
    BHyveSensorEntityDescription(
        key="temperature",
        translation_key="temperature",
        name="Temperature sensor",
        icon="mdi:thermometer",
        unique_id_suffix="temp",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        value_fn=lambda data: (
            float(temp)
            if (temp := data.get("status", {}).get("temp_f")) is not None
            else None
        ),
        attributes_fn=lambda data: {
            "location": data.get("location_name"),
        },
        available_fn=lambda _data, value: value is not None,
    ),
    BHyveSensorEntityDescription(
        key="rssi",
        translation_key="signal_strength",
        name="Signal strength",
        unique_id_suffix="rssi",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.get("status", {}).get("rssi"),
    ),
)

SENSOR_TYPES_BATTERY: tuple[BHyveSensorEntityDescription, ...] = (
    BHyveSensorEntityDescription(
        key="battery",
        translation_key="battery",
        name="Battery level",
        icon="mdi:battery",
        unique_id_suffix="battery",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: (
            _parse_battery_level(battery) if (battery := data.get("battery")) else None
        ),
        attributes_fn=lambda data: (
            {ATTR_BATTERY_LEVEL: level}
            if (battery := data.get("battery"))
            and (level := _parse_battery_level(battery))
            else {}
        ),
        icon_fn=lambda _data, value: (
            icon_for_battery_level(battery_level=int(value), charging=False)
            if value is not None
            else None
        ),
    ),
)


WATER_USAGE_DESCRIPTION = SensorEntityDescription(
    key="water_usage",
    translation_key="water_usage",
    icon="mdi:water",
    device_class=SensorDeviceClass.WATER,
    state_class=SensorStateClass.TOTAL_INCREASING,
    native_unit_of_measurement=UnitOfVolume.GALLONS,
    suggested_display_precision=1,
)

FLOW_RATE_DESCRIPTION = SensorEntityDescription(
    key="flow_rate",
    translation_key="flow_rate",
    icon="mdi:water-pump",
    device_class=SensorDeviceClass.VOLUME_FLOW_RATE,
    state_class=SensorStateClass.MEASUREMENT,
    native_unit_of_measurement=UnitOfVolumeFlowRate.GALLONS_PER_MINUTE,
    suggested_display_precision=2,
)

ATTR_CYCLE_RUN_TIME_SEC = "cycle_run_time_sec"
ATTR_CYCLE_VOLUME_GAL = "cycle_volume_gal"
ATTR_HIGH_FLOW_THRESHOLD_GPM = "high_flow_threshold_gpm"
ATTR_LOW_FLOW_THRESHOLD_GPM = "low_flow_threshold_gpm"


def zone_irrigations(
    coordinator_data: dict | None, device_id: str, zone_id: Any
) -> Iterator[dict]:
    """Yield the watering history entries for one zone of a device."""
    history = (
        (coordinator_data or {})
        .get("devices", {})
        .get(device_id, {})
        .get("history", [])
    )
    for history_item in history:
        for irrigation in history_item.get(ATTR_IRRIGATION, []):
            if irrigation.get("station") == zone_id:
                yield irrigation


def zone_measures_flow(coordinator_data: dict | None, device: dict, zone: dict) -> bool:
    """
    Return True when a zone shows signs of a flow meter.

    Orbit reports flow for some timers only. A zone with a flow_data block
    (even all zeros, before its first metered run), or a run in its history
    with a volume, has one. Timers without a meter send no flow_data.
    """
    if isinstance(zone.get("flow_data"), dict):
        return True
    return any(
        isinstance(irrigation.get("water_volume_gal"), int | float)
        for irrigation in zone_irrigations(
            coordinator_data, device.get("id", ""), zone.get("station")
        )
    )


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the BHyve sensor platform from a config entry."""
    coordinator: BHyveDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id][
        "coordinator"
    ]
    devices: list[BHyveDevice] = hass.data[DOMAIN][entry.entry_id]["devices"]

    sensors = []

    for device in devices:
        if device.get("type") == DEVICE_SPRINKLER:
            # Add state sensors
            for base_description in SENSOR_TYPES_SPRINKLER:
                description = BHyveSensorEntityDescription(
                    key=base_description.key,
                    translation_key=base_description.translation_key,
                    name=base_description.name,
                    icon=base_description.icon,
                    unique_id_suffix=base_description.unique_id_suffix,
                    device_class=base_description.device_class,
                    entity_category=base_description.entity_category,
                    value_fn=base_description.value_fn,
                    attributes_fn=base_description.attributes_fn,
                    icon_fn=base_description.icon_fn,
                    available_fn=base_description.available_fn,
                    uses_programs=base_description.uses_programs,
                )
                sensors.append(BHyveSensor(coordinator, device, description))

            # Add zone history sensors
            all_zones = device.get("zones", [])
            for zone in all_zones:
                # if the zone doesn't have a name, set it to the device's name if
                # there is only one (eg a hose timer)
                zone_name: str = zone.get("name") or (
                    device.get("name", "Unnamed Zone")
                    if len(all_zones) == 1
                    else "Unnamed Zone"
                )
                sensors.append(
                    BHyveZoneHistorySensor(
                        coordinator,
                        device,
                        zone,
                        zone_name,
                        SensorEntityDescription(
                            key="zone_history",
                            translation_key="zone_history",
                            icon="mdi:history",
                            device_class=SensorDeviceClass.TIMESTAMP,
                            entity_category=EntityCategory.DIAGNOSTIC,
                        ),
                    )
                )
                # Water usage and flow rate only mean something on a zone with
                # a flow meter. Elsewhere they are created disabled, so they do
                # not show up as a water source in the Energy dashboard.
                has_flow = zone_measures_flow(coordinator.data, device, zone)
                sensors.extend(
                    sensor_class(
                        coordinator,
                        device,
                        zone,
                        zone_name,
                        replace(description, entity_registry_enabled_default=has_flow),
                    )
                    for sensor_class, description in (
                        (BHyveZoneWaterUsageSensor, WATER_USAGE_DESCRIPTION),
                        (BHyveZoneFlowRateSensor, FLOW_RATE_DESCRIPTION),
                    )
                )

            # Add battery sensor if device has battery
            if device.get("battery", None) is not None:
                for base_description in SENSOR_TYPES_BATTERY:
                    description = BHyveSensorEntityDescription(
                        key=base_description.key,
                        translation_key=base_description.translation_key,
                        name=base_description.name,
                        icon=base_description.icon,
                        unique_id_suffix=base_description.unique_id_suffix,
                        device_class=base_description.device_class,
                        state_class=base_description.state_class,
                        native_unit_of_measurement=base_description.native_unit_of_measurement,
                        entity_category=base_description.entity_category,
                        value_fn=base_description.value_fn,
                        attributes_fn=base_description.attributes_fn,
                        icon_fn=base_description.icon_fn,
                        available_fn=base_description.available_fn,
                    )
                    sensors.append(BHyveSensor(coordinator, device, description))

        if device.get("type") == DEVICE_FLOOD:
            # Add temperature and RSSI sensors
            for base_description in SENSOR_TYPES_FLOOD:
                description = BHyveSensorEntityDescription(
                    key=base_description.key,
                    translation_key=base_description.translation_key,
                    name=base_description.name,
                    icon=base_description.icon,
                    unique_id_suffix=base_description.unique_id_suffix,
                    device_class=base_description.device_class,
                    state_class=base_description.state_class,
                    native_unit_of_measurement=base_description.native_unit_of_measurement,
                    entity_category=base_description.entity_category,
                    value_fn=base_description.value_fn,
                    attributes_fn=base_description.attributes_fn,
                    icon_fn=base_description.icon_fn,
                    available_fn=base_description.available_fn,
                )
                sensors.append(BHyveSensor(coordinator, device, description))

            # Add battery sensor
            for base_description in SENSOR_TYPES_BATTERY:
                description = BHyveSensorEntityDescription(
                    key=base_description.key,
                    translation_key=base_description.translation_key,
                    name=base_description.name,
                    icon=base_description.icon,
                    unique_id_suffix=base_description.unique_id_suffix,
                    device_class=base_description.device_class,
                    state_class=base_description.state_class,
                    native_unit_of_measurement=base_description.native_unit_of_measurement,
                    entity_category=base_description.entity_category,
                    value_fn=base_description.value_fn,
                    attributes_fn=base_description.attributes_fn,
                    icon_fn=base_description.icon_fn,
                    available_fn=base_description.available_fn,
                )
                sensors.append(BHyveSensor(coordinator, device, description))

    async_add_entities(sensors)


class BHyveSensor(BHyveCoordinatorEntity, SensorEntity):
    """Define a BHyve sensor."""

    entity_description: BHyveSensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BHyveDataUpdateCoordinator,
        device: BHyveDevice,
        description: BHyveSensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        self.entity_description = description
        self._attr_name = description.name
        super().__init__(coordinator, device)
        self._attr_unique_id = (
            f"{self._mac_address}:{self._device_id}:{description.unique_id_suffix}"
        )

    @property
    def native_value(self) -> datetime | int | float | str | None:
        """Return the state of the entity."""
        if self.entity_description.value_fn:
            return self.entity_description.value_fn(*self._fn_args)
        return None

    @property
    def _fn_args(self) -> tuple[Any, ...]:
        if self.entity_description.uses_programs:
            return (self.device_data, self.device_programs)
        return (self.device_data,)

    @property
    def icon(self) -> str | None:
        """Icon to use in the frontend, if any."""
        if self.entity_description.icon_fn:
            return self.entity_description.icon_fn(self.device_data, self.native_value)
        return super().icon

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the device state attributes."""
        if self.entity_description.attributes_fn:
            return self.entity_description.attributes_fn(*self._fn_args)
        return {}

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        if self.entity_description.available_fn:
            return super().available and self.entity_description.available_fn(
                self.device_data, self.native_value
            )
        return super().available


class BHyveZoneHistorySensor(BHyveCoordinatorEntity, SensorEntity):
    """Define a BHyve zone history sensor."""

    entity_description: SensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BHyveDataUpdateCoordinator,
        device: BHyveDevice,
        zone: dict,
        zone_name: str,
        description: SensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        self.entity_description = description
        if zone_name == device.get("name"):
            self._attr_name = "Zone history"
        else:
            self._attr_name = f"{zone_name} zone history"
        self._attr_translation_placeholders = {"zone_name": zone_name}
        super().__init__(coordinator, device)

        self._zone = zone
        self._zone_id = zone.get("station")
        self._attr_unique_id = (
            f"{self._mac_address}:{self._device_id}:{self._zone_id}:history"
        )

    @property
    def native_value(self) -> datetime | None:
        """Return the state of the entity."""
        latest = self._get_latest_irrigation()
        if not latest:
            return None
        start_time = latest.get(ATTR_START_TIME)
        if start_time:
            return orbit_time_to_local_time(start_time)
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the device state attributes."""
        latest = self._get_latest_irrigation()
        if not latest:
            return {}

        gallons = latest.get("water_volume_gal")
        litres = round(gallons * 3.785, 2) if gallons else None

        return {
            ATTR_BUDGET: latest.get(ATTR_BUDGET),
            ATTR_PROGRAM: latest.get(ATTR_PROGRAM),
            ATTR_PROGRAM_NAME: latest.get(ATTR_PROGRAM_NAME),
            ATTR_RUN_TIME: latest.get(ATTR_RUN_TIME),
            ATTR_STATUS: latest.get(ATTR_STATUS),
            ATTR_CONSUMPTION_GALLONS: gallons,
            ATTR_CONSUMPTION_LITRES: litres,
            ATTR_START_TIME: latest.get(ATTR_START_TIME),
        }

    def _get_latest_irrigation(self) -> dict | None:
        """
        Return the irrigation entry with the greatest start_time for this zone.

        All statuses are considered — skipped runs can still report flow
        consumption. Ordering is derived from start_time rather than array
        position so we don't depend on how the upstream API sorts entries.
        """
        latest: dict | None = None
        latest_start: str | None = None
        for irrigation in zone_irrigations(
            self.coordinator.data, self._device_id, self._zone_id
        ):
            start_time = irrigation.get(ATTR_START_TIME)
            if not start_time:
                continue
            if latest_start is None or start_time > latest_start:
                latest_start = start_time
                latest = irrigation
        return latest


# Runs are remembered this long after they start, so a run whose volume is
# reported or grows late is still counted once, even if it drops out of the
# history page Orbit returns in the meantime.
WATER_USAGE_RETAIN = timedelta(days=7)


def _parse_start(value: Any) -> datetime | None:
    parsed = dt_util.parse_datetime(value) if isinstance(value, str) else None
    if parsed is None or parsed.tzinfo is None:
        return None
    return dt_util.as_utc(parsed)


@dataclass
class WaterUsageStoredData(ExtraStoredData):
    """What a water usage sensor needs to keep counting across restarts."""

    total: float = 0.0
    # Latest run start counted. Older runs not in `counted` are ignored, so a
    # run is never counted twice once it is forgotten.
    watermark: datetime | None = None
    # Volume counted so far for each recent run (by UTC start), so a run
    # whose volume grows after it was first seen adds only the difference.
    counted: dict[datetime, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """Return a dict representation of the stored data."""
        return {
            "total": self.total,
            "watermark": self.watermark.isoformat() if self.watermark else None,
            "counted": {k.isoformat(): v for k, v in self.counted.items()},
        }

    @classmethod
    def from_dict(cls, restored: dict[str, Any]) -> Self | None:
        """Initialize stored data from a dict, or None if it is unusable."""
        try:
            watermark = restored.get("watermark")
            parsed_watermark = _parse_start(watermark)
            if watermark is not None and parsed_watermark is None:
                return None
            counted: dict[datetime, float] = {}
            for key, volume in (restored.get("counted") or {}).items():
                start = _parse_start(key)
                if start is None:
                    return None
                counted[start] = float(volume)
            return cls(
                total=float(restored["total"]),
                watermark=parsed_watermark,
                counted=counted,
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            return None


def _zone_sensor_name(
    description: SensorEntityDescription, device: BHyveDevice, zone_name: str
) -> SensorEntityDescription:
    """Name a per-zone sensor after its zone, unless it is the device's only one."""
    if zone_name == device.get("name"):
        return description
    return replace(description, translation_key=f"zone_{description.key}")


class BHyveZoneWaterUsageSensor(BHyveCoordinatorEntity, SensorEntity, RestoreEntity):
    """
    Cumulative water used by a zone, for the Energy dashboard.

    Orbit only reports per-run volumes for a short window of recent watering
    events, so the running total is kept here and restored across restarts.
    Each run is counted once, keyed by its start time.
    """

    entity_description: SensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BHyveDataUpdateCoordinator,
        device: BHyveDevice,
        zone: dict,
        zone_name: str,
        description: SensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        self.entity_description = _zone_sensor_name(description, device, zone_name)
        self._attr_translation_placeholders = {"zone_name": zone_name}
        super().__init__(coordinator, device)

        self._zone_id = zone.get("station")
        self._attr_unique_id = (
            f"{self._mac_address}:{self._device_id}:{self._zone_id}:water_usage"
        )
        self._usage = WaterUsageStoredData()

    @property
    def native_value(self) -> float:
        """Return the total water used, in gallons."""
        return round(self._usage.total, 3)

    @property
    def extra_restore_state_data(self) -> WaterUsageStoredData:
        """Return the counting state to persist."""
        return self._usage

    async def async_added_to_hass(self) -> None:
        """Restore the running total, then count runs since it was saved."""
        await super().async_added_to_hass()
        if (extra := await self.async_get_last_extra_data()) and (
            restored := WaterUsageStoredData.from_dict(extra.as_dict())
        ):
            self._usage = restored
        self._count_new_runs()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Count any new or grown runs before writing state."""
        self._count_new_runs()
        super()._handle_coordinator_update()

    def _zone_runs(self) -> dict[datetime, float]:
        """
        Return this zone's runs in the history window: UTC start -> gallons.

        A run with no volume yet counts as 0, so it is remembered and its
        volume is picked up when Orbit reports it.
        """
        runs: dict[datetime, float] = {}
        for irrigation in zone_irrigations(
            self.coordinator.data, self._device_id, self._zone_id
        ):
            start = _parse_start(irrigation.get(ATTR_START_TIME))
            if start is None:
                continue
            volume = irrigation.get("water_volume_gal")
            volume = float(volume) if isinstance(volume, int | float) else 0.0
            runs[start] = max(volume, runs.get(start, 0.0))
        return runs

    def _count_new_runs(self) -> None:
        """Add volume from runs not yet counted, and growth in counted runs."""
        runs = self._zone_runs()
        if not runs:
            # A failed history fetch yields no runs; keep what was counted.
            return

        usage = self._usage
        for start, volume in runs.items():
            already = usage.counted.get(start)
            if already is not None:
                if volume > already:
                    usage.total += volume - already
                    usage.counted[start] = volume
            elif usage.watermark is None or start > usage.watermark:
                usage.total += volume
                usage.counted[start] = volume

        latest = max(runs)
        if usage.watermark is None or latest > usage.watermark:
            usage.watermark = latest
        cutoff = dt_util.utcnow() - WATER_USAGE_RETAIN
        usage.counted = {k: v for k, v in usage.counted.items() if k >= cutoff}


class BHyveZoneFlowRateSensor(BHyveCoordinatorEntity, SensorEntity):
    """
    A zone's calibrated flow rate: Orbit's baseline for flow alerts.

    Orbit measures it in a flow calibration cycle and keeps it until the next
    calibration; ordinary waterings do not change it (checked on an HT25G2).
    Attributes carry the calibration cycle's volume and run time, and the
    high and low flow thresholds Orbit alerts on, when the timer reports them.
    """

    entity_description: SensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BHyveDataUpdateCoordinator,
        device: BHyveDevice,
        zone: dict,
        zone_name: str,
        description: SensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        self.entity_description = _zone_sensor_name(description, device, zone_name)
        self._attr_translation_placeholders = {"zone_name": zone_name}
        super().__init__(coordinator, device)

        self._zone_id = zone.get("station")
        self._attr_unique_id = (
            f"{self._mac_address}:{self._device_id}:{self._zone_id}:flow_rate"
        )

    def _flow_data(self) -> dict[str, Any]:
        zone = next(
            (
                z
                for z in self.device_data.get("zones", [])
                if z.get("station") == self._zone_id
            ),
            {},
        )
        flow = zone.get("flow_data")
        return flow if isinstance(flow, dict) else {}

    @property
    def native_value(self) -> float | None:
        """Return the calibrated flow rate, in gallons per minute."""
        rate = self._flow_data().get("flow_rate_gpm")
        return float(rate) if isinstance(rate, int | float) else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the calibration cycle's volume and run time, and thresholds."""
        flow = self._flow_data()
        return {
            key: flow[key]
            for key in (
                ATTR_CYCLE_VOLUME_GAL,
                ATTR_CYCLE_RUN_TIME_SEC,
                ATTR_HIGH_FLOW_THRESHOLD_GPM,
                ATTR_LOW_FLOW_THRESHOLD_GPM,
            )
            if isinstance(flow.get(key), int | float)
        }

"""Room sensors (status, guest, party, stay dates) and the property's occupancy."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import TapeChartConfigEntry
from .const import DOMAIN, MANUFACTURER, PROPERTY_DEVICE_PREFIX, ROOM_STATUSES
from .entity import TapeChartRoomEntity, setup_room_platform
from .hub import TapeChartHub
from .occupancy import OccupancyCoordinator

PARALLEL_UPDATES = 0

Room = dict[str, Any]


def _stay(room: Room) -> Room:
    return room.get("stay") or {}


def _guest(room: Room) -> Room:
    return _stay(room).get("guest") or {}


def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    parsed = dt_util.parse_datetime(value)
    # A timestamp sensor needs a time zone; a naive value would fail the write.
    return parsed if parsed is not None and parsed.tzinfo is not None else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _count(room: Room, key: str) -> int | None:
    """A party / nights count: 0 when the room has no stay (never "unknown")."""
    stay = room.get("stay")
    if not stay:
        return 0
    return _int(stay.get(key))


GUEST_LANGUAGES = ["en", "bg", "none"]


def _language(room: Room) -> str | None:
    """The guest's language; `none` when nobody is staying or arriving.

    With guest names switched off the PMS sends no guest, so the language is not known.
    """
    if not room.get("stay"):
        return "none"
    locale = _guest(room).get("locale")
    return locale if locale in ("en", "bg") else None


@dataclass(frozen=True, kw_only=True)
class TapeChartSensorDescription(SensorEntityDescription):
    """A room sensor: how to read its value and attributes off room_state."""

    value_fn: Callable[[Room], Any]
    attrs_fn: Callable[[Room], dict[str, Any]] | None = None
    status: bool = False


def _status(room: Room) -> str | None:
    status = room.get("status")
    return status if status in ROOM_STATUSES else None


def _next_arrival(room: Room) -> Room:
    return room.get("next_arrival") or {}


SENSORS: tuple[TapeChartSensorDescription, ...] = (
    TapeChartSensorDescription(
        key="status",
        translation_key="status",
        device_class=SensorDeviceClass.ENUM,
        options=list(ROOM_STATUSES),
        value_fn=_status,
        status=True,
    ),
    TapeChartSensorDescription(
        key="guest",
        translation_key="guest",
        # the owner's call (2026-10-24): the name is shown as a state; "—" when nobody is there
        value_fn=lambda room: _guest(room).get("name") or "—",
        attrs_fn=lambda room: {"companions": list(_stay(room).get("companions") or [])},
    ),
    TapeChartSensorDescription(
        key="guest_language",
        translation_key="guest_language",
        device_class=SensorDeviceClass.ENUM,
        options=GUEST_LANGUAGES,
        value_fn=_language,
    ),
    TapeChartSensorDescription(
        key="adults",
        translation_key="adults",
        value_fn=lambda room: _count(room, "adults"),
    ),
    TapeChartSensorDescription(
        key="children",
        translation_key="children",
        value_fn=lambda room: _count(room, "children"),
        attrs_fn=lambda room: {"ages": list(_stay(room).get("child_ages") or [])},
    ),
    TapeChartSensorDescription(
        key="check_in",
        translation_key="check_in",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda room: _ts(_stay(room).get("check_in_at")),
    ),
    TapeChartSensorDescription(
        key="check_out",
        translation_key="check_out",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda room: _ts(_stay(room).get("check_out_at")),
    ),
    TapeChartSensorDescription(
        key="nights",
        translation_key="nights",
        value_fn=lambda room: _count(room, "nights"),
    ),
    TapeChartSensorDescription(
        key="nights_left",
        translation_key="nights_left",
        value_fn=lambda room: _count(room, "nights_left"),
    ),
    TapeChartSensorDescription(
        key="next_arrival",
        translation_key="next_arrival",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda room: _ts(_next_arrival(room).get("check_in_at")),
        attrs_fn=lambda room: {
            "adults": _next_arrival(room).get("adults"),
            "children": _next_arrival(room).get("children"),
        },
    ),
)


Nights = list[dict[str, Any]]
FORECAST_KEYS = (
    "date",
    "rooms",
    "guests",
    "adults",
    "children",
    "arrivals",
    "departures",
    "tentative_rooms",
)


def _night(nights: Nights, index: int) -> dict[str, Any] | None:
    return nights[index] if len(nights) > index else None


def _of(index: int, key: str) -> Callable[[Nights], Any]:
    def value(nights: Nights) -> Any:
        night = _night(nights, index)
        return None if night is None else night.get(key)

    return value


def _occupancy_pct(nights: Nights) -> float | None:
    night = _night(nights, 0)
    if night is None:
        return None
    if not night["sellable"]:
        return 0.0
    return round(100 * night["rooms"] / night["sellable"], 1)


@dataclass(frozen=True, kw_only=True)
class OccupancySensorDescription(SensorEntityDescription):
    """A property sensor read off the nights (tonight first)."""

    value_fn: Callable[[Nights], Any]
    forecast: bool = False


OCCUPANCY_SENSORS: tuple[OccupancySensorDescription, ...] = (
    OccupancySensorDescription(
        key="rooms_occupied", translation_key="rooms_occupied", value_fn=_of(0, "rooms")
    ),
    OccupancySensorDescription(
        key="guests", translation_key="guests", value_fn=_of(0, "guests")
    ),
    OccupancySensorDescription(
        key="occupancy",
        translation_key="occupancy",
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=0,
        value_fn=_occupancy_pct,
    ),
    OccupancySensorDescription(
        key="rooms_out_of_service",
        translation_key="rooms_out_of_service",
        value_fn=_of(0, "out_of_service"),
    ),
    OccupancySensorDescription(
        key="arrivals_today",
        translation_key="arrivals_today",
        value_fn=_of(0, "arrivals"),
    ),
    OccupancySensorDescription(
        key="departures_today",
        translation_key="departures_today",
        value_fn=_of(0, "departures"),
    ),
    OccupancySensorDescription(
        key="rooms_tomorrow", translation_key="rooms_tomorrow", value_fn=_of(1, "rooms")
    ),
    OccupancySensorDescription(
        key="guests_tomorrow",
        translation_key="guests_tomorrow",
        value_fn=_of(1, "guests"),
    ),
    OccupancySensorDescription(
        key="occupancy_forecast",
        translation_key="occupancy_forecast",
        value_fn=_of(1, "rooms"),
        forecast=True,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TapeChartConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the room sensors and the property's occupancy sensors."""
    hub = entry.runtime_data
    async_add_entities(
        TapeChartOccupancySensor(hub, hub.occupancy, d) for d in OCCUPANCY_SENSORS
    )
    setup_room_platform(
        hass,
        hub,
        async_add_entities,
        lambda unit_id: [
            (TapeChartStatusSensor if d.status else TapeChartSensor)(hub, unit_id, d)
            for d in SENSORS
        ],
    )


class TapeChartSensor(TapeChartRoomEntity, SensorEntity):
    """A room sensor."""

    entity_description: TapeChartSensorDescription

    @property
    def native_value(self) -> Any:
        """The value off the latest room_state."""
        return self.entity_description.value_fn(self.room)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Extra attributes."""
        if self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self.room)


class TapeChartStatusSensor(TapeChartSensor):
    """The room status; the guest's names ride along as unrecorded attributes.

    Names are never an entity STATE (§9 M2): HA keeps states in history and the
    logbook, while `_unrecorded_attributes` keeps these out of the recorder.
    """

    _unrecorded_attributes = frozenset({"guest", "companions"})

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """business_date and, when sent, the names."""
        room = self.room
        attrs: dict[str, Any] = {"business_date": room.get("business_date")}
        if name := _guest(room).get("name"):
            attrs["guest"] = name
        if companions := _stay(room).get("companions"):
            attrs["companions"] = list(companions)
        return attrs


class TapeChartOccupancySensor(CoordinatorEntity[OccupancyCoordinator], SensorEntity):
    """A count of the property (counts only, never a name).

    The forecast list is read live and kept out of the recorder.
    """

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT
    _unrecorded_attributes = frozenset({"forecast"})
    entity_description: OccupancySensorDescription

    def __init__(
        self,
        hub: TapeChartHub,
        coordinator: OccupancyCoordinator,
        description: OccupancySensorDescription,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self.hub = hub
        self.entity_description = description
        self._attr_unique_id = f"{hub.property_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, PROPERTY_DEVICE_PREFIX + hub.property_id)},
            name=hub.property_name,
            manufacturer=MANUFACTURER,
            model="Property",
            configuration_url=hub.client.pms_url,
        )

    @property
    def available(self) -> bool:
        """Unavailable while the read fails or the connection is lost."""
        return (
            super().available
            and not self.hub.disconnected
            and bool(self.coordinator.data)
        )

    @property
    def native_value(self) -> Any:
        """The count off the latest nights."""
        return self.entity_description.value_fn(self.coordinator.data or [])

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """The forecast sensor: the coming nights, tonight first."""
        if not self.entity_description.forecast:
            return None
        return {
            "forecast": [
                {k: night.get(k) for k in FORECAST_KEYS}
                for night in self.coordinator.data or []
            ]
        }

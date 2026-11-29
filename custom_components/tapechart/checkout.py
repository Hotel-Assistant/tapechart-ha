"""Check-out thermostats (spec 2026-11-29): on a room's check-out its mapped
thermostat is put to the preset of the room's group.

A group is `{id, name, rooms[], hvac_mode?, temperature?, fan_mode?, preset_mode?,
swing_mode?}`; a room is in at most one group. A value the entity does not offer is
skipped. With the mode `off` the settings go first and the switch-off last (most ACs
refuse a setpoint while off); with another mode the mode goes first.
"""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

from homeassistant.components.climate import ClimateEntityFeature, HVACMode
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .mapping import climate_plan

_LOGGER = logging.getLogger(__name__)

SETTING_KEYS = ("hvac_mode", "temperature", "fan_mode", "preset_mode", "swing_mode")
# (group key, the entity's list of allowed values, the feature, the service)
_LISTED: tuple[tuple[str, str, ClimateEntityFeature, str], ...] = (
    ("fan_mode", "fan_modes", ClimateEntityFeature.FAN_MODE, "set_fan_mode"),
    (
        "preset_mode",
        "preset_modes",
        ClimateEntityFeature.PRESET_MODE,
        "set_preset_mode",
    ),
    ("swing_mode", "swing_modes", ClimateEntityFeature.SWING_MODE, "set_swing_mode"),
)


def clean_groups(raw: Any) -> list[dict[str, Any]]:
    """The stored groups, without malformed ones."""
    groups: list[dict[str, Any]] = []
    for group in raw if isinstance(raw, list) else []:
        if not isinstance(group, dict) or not group.get("id"):
            continue
        rooms = [str(r) for r in group.get("rooms") or [] if r]
        groups.append({**group, "rooms": rooms})
    return groups


def checkout_group_of(raw: Any, unit_id: str) -> dict[str, Any] | None:
    """The group the room belongs to, or None."""
    for group in clean_groups(raw):
        if unit_id in group["rooms"]:
            return group
    return None


def checkout_calls(
    attributes: Mapping[str, Any], group: Mapping[str, Any]
) -> list[tuple[str, dict[str, Any]]]:
    """The climate services to call, in order, as (service, data without entity_id)."""
    features = attributes.get("supported_features")
    features = features if isinstance(features, int) else 0
    modes = attributes.get("hvac_modes") or []
    calls: list[tuple[str, dict[str, Any]]] = []

    temperature = group.get("temperature")
    if temperature is not None and features & ClimateEntityFeature.TARGET_TEMPERATURE:
        plan = climate_plan(attributes, temperature, None)
        if plan is not None and plan[1] is not None:
            calls.append(("set_temperature", {"temperature": plan[1]}))
    for key, allowed, feature, service in _LISTED:
        value = group.get(key)
        if value and features & feature and value in (attributes.get(allowed) or []):
            calls.append((service, {key: value}))

    mode = group.get("hvac_mode")
    if mode == HVACMode.OFF:
        if HVACMode.OFF in modes:
            calls.append(("set_hvac_mode", {"hvac_mode": HVACMode.OFF}))
        elif features & ClimateEntityFeature.TURN_OFF:
            calls.append(("turn_off", {}))
    elif mode and mode in modes:
        calls.insert(0, ("set_hvac_mode", {"hvac_mode": mode}))
    return calls


async def async_apply_checkout(
    hass: HomeAssistant, entity_id: str, group: Mapping[str, Any], room: str
) -> None:
    """Run the group's calls on the entity; one failing call does not stop the rest."""
    state = hass.states.get(entity_id)
    if state is None:
        _LOGGER.warning("Tape Chart check-out %s: %s does not exist", room, entity_id)
        return
    calls = checkout_calls(state.attributes, group)
    done: list[str] = []
    for service, data in calls:
        try:
            await hass.services.async_call(
                "climate", service, {"entity_id": entity_id, **data}, blocking=True
            )
            done.append(f"{service} {data}" if data else service)
        except (HomeAssistantError, ValueError) as err:
            _LOGGER.warning(
                "Tape Chart check-out %s: %s %s on %s failed: %s",
                room,
                service,
                data,
                entity_id,
                err,
            )
    _LOGGER.info(
        "Tape Chart check-out %s (%s): %s",
        room,
        group.get("name") or group.get("id"),
        "; ".join(done) or "nothing applicable",
    )

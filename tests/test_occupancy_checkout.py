"""Occupancy sensors and check-out thermostats (spec 2026-11-29)."""

from __future__ import annotations

import copy
from datetime import timedelta
import json
from typing import Any

from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_mock_service,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.tapechart.checkout import checkout_calls
from custom_components.tapechart.const import DOMAIN
from custom_components.tapechart.sensor import TapeChartOccupancySensor

from .conftest import (
    OCCUPANCY_URL,
    PROPERTY,
    U205,
    U206,
    U207,
    U208,
    WEBHOOK_ID,
    sign,
)

PATH = f"/api/webhook/{WEBHOOK_ID}"
F = ClimateEntityFeature
AC = {
    "min_temp": 16,
    "max_temp": 30,
    "target_temp_step": 1,
    "hvac_modes": ["off", "heat", "cool", "auto"],
    "fan_modes": ["auto", "low", "high"],
    "swing_modes": ["on", "off"],
    "supported_features": F.TARGET_TEMPERATURE
    | F.FAN_MODE
    | F.SWING_MODE
    | F.TURN_OFF
    | F.TURN_ON,
}
FLOOR = {
    "min_temp": 5,
    "max_temp": 35,
    "target_temp_step": 0.5,
    "hvac_modes": ["off", "heat"],
    "preset_modes": ["comfort", "eco"],
    "supported_features": F.TARGET_TEMPERATURE | F.PRESET_MODE,
}


def _occ(hass: HomeAssistant, key: str):
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{PROPERTY}_{key}"
    )
    assert entity_id, key
    return hass.states.get(entity_id)


async def _push(client, room: dict[str, Any]):
    body = json.dumps({"type": "room_state", "room": room}).encode()
    resp = await client.post(PATH, data=body, headers=sign(body))
    assert resp.status == 200


def _occupancy_calls(aioclient_mock: AiohttpClientMocker) -> int:
    return sum(1 for c in aioclient_mock.mock_calls if str(c[1]) == OCCUPANCY_URL)


# -- occupancy ---------------------------------------------------------------


async def test_occupancy_sensors(hass: HomeAssistant, setup_entry) -> None:
    """Counts of the property device; entity ids `sensor.<property>_<key>`."""
    await setup_entry()
    expected = {
        "rooms_occupied": "6",
        "guests": "11",
        "occupancy": "75.0",
        "rooms_out_of_service": "1",
        "arrivals_today": "2",
        "departures_today": "1",
        "rooms_tomorrow": "4",
        "guests_tomorrow": "7",
        "occupancy_forecast": "4",
    }
    for key, value in expected.items():
        state = _occ(hass, key)
        assert state.state == value, key
        assert state.attributes["state_class"] == "measurement", key
    assert _occ(hass, "rooms_occupied").entity_id == "sensor.villa_bozhe_rooms_occupied"
    assert _occ(hass, "occupancy").attributes["unit_of_measurement"] == "%"
    forecast = _occ(hass, "occupancy_forecast").attributes["forecast"]
    assert len(forecast) == 14
    assert forecast[1] == {
        "date": "2026-11-30",
        "rooms": 4,
        "guests": 7,
        "adults": 7,
        "children": 0,
        "arrivals": 0,
        "departures": 2,
        "tentative_rooms": 1,
    }
    assert "forecast" in TapeChartOccupancySensor._unrecorded_attributes


async def test_occupancy_read_fails(
    hass: HomeAssistant, setup_entry, aioclient_mock: AiohttpClientMocker
) -> None:
    """An older PMS without /occupancy: the setup works, the counts are unavailable."""
    entry = await setup_entry()
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        OCCUPANCY_URL, status=404, json={"ok": False, "error": "not_found"}
    )
    await entry.runtime_data.occupancy.async_refresh()
    await hass.async_block_till_done()
    assert _occ(hass, "rooms_occupied").state == STATE_UNAVAILABLE
    assert entry.state.name == "LOADED"


async def test_a_pushed_room_refreshes_the_counts(
    hass: HomeAssistant,
    setup_entry,
    aioclient_mock: AiohttpClientMocker,
    hass_client_no_auth,
    rooms_answer,
) -> None:
    """A room push asks for the counts again, once, after the cooldown."""
    await setup_entry()
    client = await hass_client_no_auth()
    before = _occupancy_calls(aioclient_mock)
    for version in (200, 201, 202):
        room = copy.deepcopy(rooms_answer["rooms"][1])
        room["version"] = version
        await _push(client, room)
    await hass.async_block_till_done()
    assert _occupancy_calls(aioclient_mock) == before
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()
    assert _occupancy_calls(aioclient_mock) == before + 1


# -- check-out thermostats: the plan ----------------------------------------


def test_off_group_sets_first_and_switches_off_last() -> None:
    """An AC group: setpoint, fan, swing, then off."""
    group = {
        "hvac_mode": "off",
        "temperature": 23,
        "fan_mode": "auto",
        "swing_mode": "off",
    }
    assert checkout_calls(AC, group) == [
        ("set_temperature", {"temperature": 23.0}),
        ("set_fan_mode", {"fan_mode": "auto"}),
        ("set_swing_mode", {"swing_mode": "off"}),
        ("set_hvac_mode", {"hvac_mode": "off"}),
    ]


def test_on_group_sets_the_mode_first() -> None:
    """A floor-heating group: mode first, then setpoint and preset; it stays on."""
    group = {"hvac_mode": "heat", "temperature": 21.3, "preset_mode": "eco"}
    assert checkout_calls(FLOOR, group) == [
        ("set_hvac_mode", {"hvac_mode": "heat"}),
        ("set_temperature", {"temperature": 21.5}),
        ("set_preset_mode", {"preset_mode": "eco"}),
    ]


def test_unsupported_values_are_skipped() -> None:
    """A mode, fan, preset the entity lacks, or a setpoint out of range: skipped."""
    group = {
        "hvac_mode": "cool",
        "temperature": 40,
        "fan_mode": "auto",
        "preset_mode": "away",
    }
    assert checkout_calls(FLOOR, group) == []
    # no `off` mode but TURN_OFF: turn_off
    attrs = {**AC, "hvac_modes": ["heat", "cool"]}
    assert checkout_calls(attrs, {"hvac_mode": "off"}) == [("turn_off", {})]


# -- check-out thermostats: on the check-out --------------------------------


async def test_checkout_resets_the_mapped_thermostat(
    hass: HomeAssistant, setup_entry, hass_client_no_auth, rooms_answer
) -> None:
    """The check-out of 208 (AC group) and of 207 (floor group) — only their own
    mapped thermostats, each in its order; a room in no group is not touched."""
    hass.states.async_set("climate.ac_208", "cool", AC)
    hass.states.async_set("climate.floor_207", "heat", FLOOR)
    hass.states.async_set("climate.room_206", "heat", FLOOR)
    calls: list[tuple[str, dict[str, Any]]] = []
    for service in (
        "set_temperature",
        "set_hvac_mode",
        "set_fan_mode",
        "set_preset_mode",
    ):
        async_mock_service(hass, "climate", service)

    def _record(event) -> None:
        if event.data["domain"] == "climate":
            calls.append((event.data["service"], dict(event.data["service_data"])))

    hass.bus.async_listen("call_service", _record)
    await setup_entry(
        options={
            "mapping": {
                U208: {"climate": "climate.ac_208"},
                U207: {"climate": "climate.floor_207"},
                U206: {"climate": "climate.room_206"},
            },
            "checkout_groups": [
                {
                    "id": "ac",
                    "name": "Air con",
                    "rooms": [U208, U205],
                    "hvac_mode": "off",
                    "temperature": 23,
                    "fan_mode": "auto",
                },
                {
                    "id": "fl",
                    "name": "Floor",
                    "rooms": [U207],
                    "temperature": 22,
                    "preset_mode": "eco",
                },
            ],
        }
    )
    client = await hass_client_no_auth()

    # 208: departing → departed = checked_out
    room = copy.deepcopy(rooms_answer["rooms"][3])
    room.update(version=300, status="departed")
    await _push(client, room)
    await hass.async_block_till_done()
    assert calls == [
        ("set_temperature", {"entity_id": "climate.ac_208", "temperature": 23.0}),
        ("set_fan_mode", {"entity_id": "climate.ac_208", "fan_mode": "auto"}),
        ("set_hvac_mode", {"entity_id": "climate.ac_208", "hvac_mode": "off"}),
    ]

    # 207: a named checked_out event; no mode in the group → it stays as it is
    calls.clear()
    room = copy.deepcopy(rooms_answer["rooms"][2])
    room.update(version=301, events=["checked_out"])
    await _push(client, room)
    await hass.async_block_till_done()
    assert calls == [
        ("set_temperature", {"entity_id": "climate.floor_207", "temperature": 22.0}),
        ("set_preset_mode", {"entity_id": "climate.floor_207", "preset_mode": "eco"}),
    ]

    # 206: mapped but in no group; and 207 again with another event → nothing
    calls.clear()
    room = copy.deepcopy(rooms_answer["rooms"][1])
    room.update(version=302, events=["checked_out"])
    await _push(client, room)
    room = copy.deepcopy(rooms_answer["rooms"][2])
    room.update(version=303, events=["stay_changed"])
    await _push(client, room)
    await hass.async_block_till_done()
    assert calls == []


# -- check-out thermostats: the options menu --------------------------------


async def test_checkout_groups_flow(hass: HomeAssistant, setup_entry) -> None:
    """Add a group, add a second (the first's rooms are not offered), edit, delete."""
    hass.states.async_set("climate.ac_208", "cool", AC)
    entry = await setup_entry(
        options={"mapping": {U208: {"climate": "climate.ac_208"}}}
    )
    flows = hass.config_entries.options

    result = await flows.async_init(entry.entry_id)
    assert "checkout_groups" in result["menu_options"]
    # no group yet: straight to the group form
    result = await flows.async_configure(
        result["flow_id"], {"next_step_id": "checkout_groups"}
    )
    assert result["step_id"] == "checkout_group"
    schema = result["data_schema"].schema
    modes = next(v for k, v in schema.items() if k == "hvac_mode").config["options"]
    assert modes == ["off", "heat", "cool", "auto"]  # what the mapped thermostats offer
    assert "delete" not in schema

    result = await flows.async_configure(
        result["flow_id"], {"name": "AC", "rooms": [U208]}
    )
    assert result["errors"] == {"base": "no_settings"}
    result = await flows.async_configure(
        result["flow_id"],
        {"name": "AC", "rooms": [U208, U205], "hvac_mode": "off", "temperature": 23},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    groups = entry.options["checkout_groups"]
    assert len(groups) == 1
    assert {k: v for k, v in groups[0].items() if k != "id"} == {
        "name": "AC",
        "rooms": [U208, U205],
        "hvac_mode": "off",
        "temperature": 23,
    }
    assert entry.options["mapping"] == {U208: {"climate": "climate.ac_208"}}

    # a second group: 205 and 208 are taken
    result = await flows.async_init(entry.entry_id)
    result = await flows.async_configure(
        result["flow_id"], {"next_step_id": "checkout_groups"}
    )
    assert result["step_id"] == "checkout_groups"
    result = await flows.async_configure(result["flow_id"], {"group": "__new__"})
    rooms = next(v for k, v in result["data_schema"].schema.items() if k == "rooms")
    offered = {o["value"] for o in rooms.config["options"]}
    assert U205 not in offered and U208 not in offered and U206 in offered
    result = await flows.async_configure(
        result["flow_id"], {"name": "Floor", "rooms": [U206], "temperature": 21}
    )
    groups = entry.options["checkout_groups"]
    assert [g["name"] for g in groups] == ["AC", "Floor"]
    assert groups[1]["rooms"] == [U206]

    # edit the first, then delete it
    first = groups[0]["id"]
    result = await flows.async_init(entry.entry_id)
    result = await flows.async_configure(
        result["flow_id"], {"next_step_id": "checkout_groups"}
    )
    result = await flows.async_configure(result["flow_id"], {"group": first})
    assert "delete" in result["data_schema"].schema
    result = await flows.async_configure(
        result["flow_id"],
        {"name": "AC rooms", "rooms": [U208], "hvac_mode": "off", "temperature": 24},
    )
    groups = entry.options["checkout_groups"]
    assert (
        groups[0]["id"],
        groups[0]["name"],
        groups[0]["rooms"],
        groups[0]["temperature"],
    ) == (
        first,
        "AC rooms",
        [U208],
        24,
    )
    result = await flows.async_init(entry.entry_id)
    result = await flows.async_configure(
        result["flow_id"], {"next_step_id": "checkout_groups"}
    )
    result = await flows.async_configure(result["flow_id"], {"group": first})
    result = await flows.async_configure(
        result["flow_id"], {"name": "AC rooms", "rooms": [U208], "delete": True}
    )
    assert [g["name"] for g in entry.options["checkout_groups"]] == ["Floor"]

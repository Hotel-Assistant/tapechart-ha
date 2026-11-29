"""The property's occupancy: counts per night from the PMS (spec 2026-11-29).

Read every 15 minutes and shortly after the PMS pushes a room, for energy planning
(e.g. a battery optimizer). Counts only: no names ever come with it.
"""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import TapeChartAuthError, TapeChartClient, TapeChartError
from .const import DOMAIN, OCCUPANCY_INTERVAL_MINUTES, OCCUPANCY_PUSH_COOLDOWN

_LOGGER = logging.getLogger(__name__)

NIGHT_KEYS = (
    "rooms",
    "guests",
    "adults",
    "children",
    "arrivals",
    "departures",
    "tentative_rooms",
    "out_of_service",
    "sellable",
)


def _count(value: Any) -> int:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0
        else 0
    )


def clean_nights(raw: Any) -> list[dict[str, Any]]:
    """The answer's nights, each `{date, <counts>}`; anything malformed is dropped."""
    nights: list[dict[str, Any]] = []
    for night in raw if isinstance(raw, list) else []:
        if not isinstance(night, dict) or not isinstance(night.get("date"), str):
            continue
        nights.append(
            {"date": night["date"], **{k: _count(night.get(k)) for k in NIGHT_KEYS}}
        )
    return nights


class OccupancyCoordinator(DataUpdateCoordinator[list[dict[str, Any]]]):
    """Reads /occupancy; data = the nights, tonight first."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: TapeChartClient,
        on_auth_failed: Any,
    ) -> None:
        """Initialize."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} occupancy",
            update_interval=timedelta(minutes=OCCUPANCY_INTERVAL_MINUTES),
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=OCCUPANCY_PUSH_COOLDOWN, immediate=False
            ),
        )
        self._client = client
        self._on_auth_failed = on_auth_failed

    async def _async_update_data(self) -> list[dict[str, Any]]:
        try:
            answer = await self._client.async_get_occupancy()
        except TapeChartAuthError as err:
            self._on_auth_failed()
            raise UpdateFailed("unauthorized") from err
        except TapeChartError as err:
            raise UpdateFailed(err.slug) from err
        return clean_nights(answer.get("nights"))

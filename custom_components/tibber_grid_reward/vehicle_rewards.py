"""Grid Rewards earned per vehicle.

Tibber only reports a vehicle's Grid Rewards per charging period of its
current (or last) charging session: ``vehicle.charging.days[].periods[]``,
each with a ``gridReward`` amount. Older sessions drop out of that list, so
the amounts are kept in a small local ledger, per session and per local day,
from which today, this week and this month are summed.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .client import TibberAPI
from .coordinator import TibberBlockData, TibberQueryDataCoordinator
from .query_blocks import (
    GLOBAL_QUERY_BLOCK_REGISTRY,
    GraphQLQueryBlock,
    GraphQLQueryComposer,
)

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY_PREFIX = "tibber_grid_reward_vehicle_rewards"
SAVE_DELAY_SECONDS = 10

# Days kept in the ledger; enough for "this month" plus margin.
RETENTION_DAYS = 70


class VehicleChargingBlock(GraphQLQueryBlock):
    """Query block for a vehicle's charging periods and their Grid Rewards."""

    name = "vehicle_charging"
    root_field = "me"

    def get_variable_definitions(self) -> dict[str, str]:
        return {"$vehicleId": "String!"}

    def get_variables(
        self, now: datetime, home_id: str, device_id: str | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        return {"vehicleId": device_id}

    def get_query_fragment(self) -> str:
        return """vehicle(id: $vehicleId) {
  charging {
    sessionStartedAt
    currency
    days {
      date
      periods {
        startAt
        stopAt
        type
        gridReward
      }
    }
    summary {
      gridRewards
    }
  }
}"""

    def parse_response(self, root_data: dict[str, Any]) -> dict[str, Any]:
        vehicle = root_data.get("vehicle") or {}
        charging = vehicle.get("charging") if isinstance(vehicle, dict) else None
        return charging if isinstance(charging, dict) else {}


GLOBAL_QUERY_BLOCK_REGISTRY.register(VehicleChargingBlock, "vehicle_charging")


def create_vehicle_charging_composer() -> GraphQLQueryComposer:
    """Return a composer for a vehicle's charging periods."""
    return GraphQLQueryComposer(
        blocks=[VehicleChargingBlock()],
        operation_name="GetVehicleCharging",
        root_field="me",
    )


def _local_date(timestamp: str | None) -> date | None:
    """Return the local calendar date of an ISO timestamp."""
    if not timestamp:
        return None
    parsed = dt_util.parse_datetime(timestamp)
    if parsed is None:
        return None
    return dt_util.as_local(parsed).date()


def rewards_per_day(charging: dict[str, Any]) -> dict[str, float]:
    """Sum a charging session's Grid Rewards per local day (ISO date)."""
    totals: dict[str, float] = {}
    for day in charging.get("days") or []:
        if not isinstance(day, dict):
            continue
        for period in day.get("periods") or []:
            if not isinstance(period, dict):
                continue
            reward = period.get("gridReward")
            if reward is None:
                continue
            try:
                amount = float(reward)
            except (TypeError, ValueError):
                continue
            day_of_period = _local_date(period.get("startAt"))
            key = day_of_period.isoformat() if day_of_period else day.get("date")
            if not key:
                continue
            totals[key] = totals.get(key, 0.0) + amount
    return {key: round(value, 6) for key, value in totals.items()}


def _session_key(charging: dict[str, Any]) -> str | None:
    """Identify a charging session by its start time."""
    if charging.get("sessionStartedAt"):
        return str(charging["sessionStartedAt"])
    for day in charging.get("days") or []:
        for period in (day or {}).get("periods") or []:
            if (period or {}).get("startAt"):
                return str(period["startAt"])
    return None


class VehicleGridRewardLedger:
    """Persisted Grid Rewards of one vehicle, per charging session and day.

    Each update replaces the amounts of the session it describes, so periods
    that Tibber splits, merges or revises are never counted twice.
    """

    def __init__(self, hass: HomeAssistant, vehicle_id: str) -> None:
        self._hass = hass
        self._store: Store = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_PREFIX}_{vehicle_id}"
        )
        self._sessions: dict[str, dict[str, float]] = {}
        self.currency: str | None = None

    async def async_load(self) -> None:
        """Load the ledger from storage."""
        stored = await self._store.async_load()
        if isinstance(stored, dict):
            sessions = stored.get("sessions")
            if isinstance(sessions, dict):
                self._sessions = {
                    str(key): {str(d): float(v) for d, v in days.items()}
                    for key, days in sessions.items()
                    if isinstance(days, dict)
                }
            self.currency = stored.get("currency")

    def _data_to_save(self) -> dict[str, Any]:
        return {"sessions": self._sessions, "currency": self.currency}

    def update(self, charging: dict[str, Any] | None) -> bool:
        """Record the rewards of a charging snapshot; return whether anything changed."""
        if not charging:
            return False
        changed = False
        if charging.get("currency") and charging["currency"] != self.currency:
            self.currency = charging["currency"]
            changed = True

        session = _session_key(charging)
        per_day = rewards_per_day(charging)
        if session and per_day:
            merged = {**self._sessions.get(session, {}), **per_day}
            if merged != self._sessions.get(session):
                self._sessions[session] = merged
                changed = True

        if self._prune(dt_util.now().date()):
            changed = True
        if changed:
            self._store.async_delay_save(self._data_to_save, SAVE_DELAY_SECONDS)
        return changed

    def _prune(self, today: date) -> bool:
        """Drop days older than the retention window."""
        cutoff = (today - timedelta(days=RETENTION_DAYS)).isoformat()
        changed = False
        for session in list(self._sessions):
            days = self._sessions[session]
            kept = {d: v for d, v in days.items() if d >= cutoff}
            if kept != days:
                changed = True
                if kept:
                    self._sessions[session] = kept
                else:
                    del self._sessions[session]
        return changed

    def total(self, start: date, end: date) -> float:
        """Sum the rewards of all sessions from start to end (inclusive)."""
        first, last = start.isoformat(), end.isoformat()
        return round(
            sum(
                value
                for days in self._sessions.values()
                for day, value in days.items()
                if first <= day <= last
            ),
            4,
        )

    def total_for_period(self, period: str, today: date | None = None) -> float:
        """Sum the rewards for TODAY, WEEK (from Monday) or MONTH."""
        today = today or dt_util.now().date()
        if period == "TODAY":
            start = today
        elif period == "WEEK":
            start = today - timedelta(days=today.weekday())
        elif period == "MONTH":
            start = today.replace(day=1)
        else:
            raise ValueError(f"Unknown period {period}")
        return self.total(start, today)


class TibberVehicleRewardCoordinator(TibberQueryDataCoordinator):
    """Poll a vehicle's charging periods and keep its reward ledger current."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: TibberAPI,
        home_id: str,
        vehicle_id: str,
        ledger: VehicleGridRewardLedger,
        *,
        config_entry: Any = None,
    ) -> None:
        super().__init__(
            hass,
            api,
            home_id,
            device_id=vehicle_id,
            composer=create_vehicle_charging_composer(),
            name=f"Tibber Vehicle {vehicle_id}",
            config_entry=config_entry,
        )
        self.ledger = ledger
        # The sums depend on the date as well as on the data: notify the
        # sensors after every poll so today/week/month roll over in time.
        self.always_update = True

    async def _async_update_data(self) -> TibberBlockData:
        data = await super()._async_update_data()
        self.ledger.update(data.get("vehicle_charging"))
        return data

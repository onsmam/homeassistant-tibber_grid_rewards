"""Tests for per-vehicle Grid Rewards."""

from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.tibber_grid_reward.const import DOMAIN
from custom_components.tibber_grid_reward.coordinator import TibberBlockData
from custom_components.tibber_grid_reward.query_blocks import (
    GLOBAL_QUERY_BLOCK_REGISTRY,
)
from custom_components.tibber_grid_reward.sensor import (
    VEHICLE_GRID_REWARD_SENSORS,
    VehicleGridRewardSensor,
)
from custom_components.tibber_grid_reward.vehicle_rewards import (
    RETENTION_DAYS,
    TibberVehicleRewardCoordinator,
    VehicleChargingBlock,
    VehicleGridRewardLedger,
    create_vehicle_charging_composer,
    rewards_per_day,
)

# Shaped after a real vehicle.charging response: one session from the evening
# of 26 Dec into 27 Dec, local time Europe/Amsterdam.
SESSION_A = {
    "sessionStartedAt": "2026-12-26T18:22:07+01:00",
    "currency": "EUR",
    "days": [
        {
            "date": "2026-12-26",
            "periods": [
                {
                    "startAt": "2026-12-26T18:22:08+01:00",
                    "stopAt": "2026-12-27T00:46:42+01:00",
                    "type": "no_activity",
                    "gridReward": None,
                }
            ],
        },
        {
            "date": "2026-12-27",
            "periods": [
                {
                    "startAt": "2026-12-27T00:46:42+01:00",
                    "stopAt": "2026-12-27T01:16:56+01:00",
                    "type": "grid_reward_charging",
                    "gridReward": 0.08,
                },
                {
                    "startAt": "2026-12-27T02:59:25+01:00",
                    "stopAt": "2026-12-27T03:16:51+01:00",
                    "type": "grid_reward_paused",
                    "gridReward": 0.054,
                },
                {
                    "startAt": "2026-12-27T03:32:21+01:00",
                    "stopAt": "2026-12-27T04:06:02+01:00",
                    "type": "charged",
                    "gridReward": 0,
                },
                {
                    "startAt": "2026-12-27T07:45:41+01:00",
                    "stopAt": "2026-12-27T08:30:43+01:00",
                    "type": "grid_reward_paused",
                    "gridReward": 0.144,
                },
            ],
        },
    ],
    "summary": {"gridRewards": 0.278},
}


@pytest.fixture(autouse=True)
def amsterdam_time_zone():
    """Run every test in the Europe/Amsterdam time zone."""
    original = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Europe/Amsterdam"))
    yield
    dt_util.set_default_time_zone(original)


@pytest.fixture
def ledger():
    """Return a ledger with a mocked store."""
    with patch(
        "custom_components.tibber_grid_reward.vehicle_rewards.Store"
    ) as store_cls:
        store = store_cls.return_value
        store.async_load = AsyncMock(return_value=None)
        store.async_delay_save = MagicMock()
        yield VehicleGridRewardLedger(MagicMock(), "vehicle1")


def _at(year, month, day, hour=12):
    """Return a fixed 'now' in local time."""
    return datetime(year, month, day, hour, tzinfo=ZoneInfo("Europe/Amsterdam"))


def test_vehicle_charging_block_query():
    """The block queries the vehicle at the me root with its own variable."""
    composer = create_vehicle_charging_composer()
    query = composer.build_query()
    assert "query GetVehicleCharging($vehicleId: String!)" in query
    assert "vehicle(id: $vehicleId)" in query
    assert "gridReward" in query
    assert "$homeId" not in query

    variables = composer.build_variables(datetime.now(UTC), "home1", "vehicle1")
    assert variables == {"vehicleId": "vehicle1"}
    assert "vehicle_charging" in GLOBAL_QUERY_BLOCK_REGISTRY


def test_vehicle_charging_block_parse():
    """The block returns the charging object, or an empty dict."""
    composer = create_vehicle_charging_composer()
    parsed = composer.parse_response(
        {"data": {"me": {"vehicle": {"charging": SESSION_A}}}}
    )
    assert parsed["vehicle_charging"] == SESSION_A

    block = VehicleChargingBlock()
    assert block.parse_response({}) == {}
    assert block.parse_response({"vehicle": None}) == {}
    assert block.parse_response({"vehicle": {"charging": None}}) == {}


def test_rewards_per_day():
    """Rewards are summed per local day of the period start."""
    assert rewards_per_day(SESSION_A) == {"2026-12-27": 0.278}


def test_rewards_per_day_crosses_midnight_and_skips_bad_values():
    """A period counts on the day it starts; invalid entries are ignored."""
    charging = {
        "days": [
            None,
            {
                "date": "2026-12-27",
                "periods": [
                    None,
                    # 23:30 UTC on the 26th is 00:30 on the 27th in Amsterdam
                    {"startAt": "2026-12-26T23:30:00+00:00", "gridReward": 0.1},
                    {"startAt": "2026-12-27T10:00:00+01:00", "gridReward": "x"},
                    {"startAt": None, "gridReward": 0.2},
                ],
            },
            {"date": None, "periods": [{"startAt": None, "gridReward": 0.5}]},
        ]
    }
    assert rewards_per_day(charging) == {"2026-12-27": 0.3}


def test_ledger_replaces_revised_session(ledger):
    """A later snapshot of the same session replaces, not adds to, its days."""
    with patch.object(dt_util, "now", return_value=_at(2026, 12, 27)):
        assert ledger.update(SESSION_A) is True
        assert ledger.total_for_period("TODAY") == 0.278
        assert ledger.currency == "EUR"

        # Tibber splits the first period in two and the session grows.
        revised = {
            **SESSION_A,
            "days": [
                {
                    "date": "2026-12-27",
                    "periods": [
                        {"startAt": "2026-12-27T00:46:42+01:00", "gridReward": 0.03},
                        {"startAt": "2026-12-27T01:00:00+01:00", "gridReward": 0.05},
                        {"startAt": "2026-12-27T02:59:25+01:00", "gridReward": 0.054},
                        {"startAt": "2026-12-27T07:45:41+01:00", "gridReward": 0.144},
                        {"startAt": "2026-12-27T09:44:13+01:00", "gridReward": 0.048},
                    ],
                }
            ],
        }
        assert ledger.update(revised) is True
        assert ledger.total_for_period("TODAY") == 0.326

        # The same snapshot again changes nothing.
        assert ledger.update(revised) is False
    ledger._store.async_delay_save.assert_called()


def test_ledger_keeps_finished_sessions(ledger):
    """Days of an earlier session stay counted once a new session starts."""
    earlier = {
        "sessionStartedAt": "2026-12-22T19:30:29+01:00",
        "currency": "EUR",
        "days": [
            {
                "date": "2026-12-23",
                "periods": [
                    {"startAt": "2026-12-23T01:44:00+01:00", "gridReward": 0.119},
                    {"startAt": "2026-12-23T03:31:00+01:00", "gridReward": 0.055},
                ],
            }
        ],
    }
    with patch.object(dt_util, "now", return_value=_at(2026, 12, 27)):
        ledger.update(earlier)
        ledger.update(SESSION_A)
        today = date(2026, 12, 27)
        assert ledger.total_for_period("TODAY", today) == 0.278
        # Week starts Monday 21 Dec
        assert ledger.total_for_period("WEEK", today) == 0.452
        assert ledger.total_for_period("MONTH", today) == 0.452
        # Next week only holds what falls in it
        assert ledger.total_for_period("WEEK", date(2026, 12, 28)) == 0
        assert ledger.total_for_period("MONTH", date(2027, 1, 1)) == 0
    with pytest.raises(ValueError):
        ledger.total_for_period("YEAR", today)


def test_ledger_ignores_empty_snapshots(ledger):
    """Snapshots without rewards or session do not change the ledger."""
    with patch.object(dt_util, "now", return_value=_at(2026, 12, 27)):
        assert ledger.update(None) is False
        assert ledger.update({}) is False
        assert ledger.update({"sessionStartedAt": "x", "days": []}) is False
    ledger._store.async_delay_save.assert_not_called()


def test_ledger_session_key_falls_back_to_first_period(ledger):
    """Without sessionStartedAt the first period start identifies the session."""
    charging = {
        "days": [
            {"periods": [{"startAt": "2026-12-27T01:00:00+01:00", "gridReward": 0.1}]}
        ]
    }
    with patch.object(dt_util, "now", return_value=_at(2026, 12, 27)):
        assert ledger.update(charging) is True
    assert ledger._sessions == {"2026-12-27T01:00:00+01:00": {"2026-12-27": 0.1}}


def test_ledger_prunes_old_days(ledger):
    """Days beyond the retention window are dropped."""
    ledger._sessions = {
        "old": {"2026-09-01": 1.0},
        "mixed": {"2026-09-02": 1.0, "2026-12-20": 0.5},
    }
    with patch.object(dt_util, "now", return_value=_at(2026, 12, 27)):
        assert RETENTION_DAYS < 100
        assert ledger.update({"currency": "EUR"}) is True
    assert ledger._sessions == {"mixed": {"2026-12-20": 0.5}}


async def test_ledger_load(ledger):
    """Stored sessions and currency are restored; bad data is ignored."""
    ledger._store.async_load = AsyncMock(
        return_value={
            "sessions": {"s1": {"2026-12-27": 0.25}, "bad": "x"},
            "currency": "EUR",
        }
    )
    await ledger.async_load()
    assert ledger._sessions == {"s1": {"2026-12-27": 0.25}}
    assert ledger.currency == "EUR"
    assert ledger._data_to_save() == {
        "sessions": {"s1": {"2026-12-27": 0.25}},
        "currency": "EUR",
    }

    ledger._store.async_load = AsyncMock(return_value=None)
    await ledger.async_load()
    assert ledger._sessions == {"s1": {"2026-12-27": 0.25}}


async def test_vehicle_reward_coordinator_updates_ledger(ledger):
    """Each poll records the charging snapshot in the ledger."""
    hass = MagicMock(spec=HomeAssistant)
    api = MagicMock()
    api.execute_query_blocks = AsyncMock(return_value={"vehicle_charging": SESSION_A})
    coordinator = TibberVehicleRewardCoordinator(hass, api, "home1", "vehicle1", ledger)
    assert coordinator.always_update is True
    assert coordinator.device_id == "vehicle1"
    assert coordinator.name == "Tibber Vehicle vehicle1"

    with patch.object(dt_util, "now", return_value=_at(2026, 12, 27)):
        data = await coordinator._async_update_data()
        assert isinstance(data, TibberBlockData)
        assert ledger.total_for_period("TODAY") == 0.278

    _, kwargs = api.execute_query_blocks.call_args
    assert kwargs["device_id"] == "vehicle1"


def test_vehicle_grid_reward_sensor(ledger):
    """The sensors sum the ledger per period and expose the session total."""
    coordinator = MagicMock(spec=TibberVehicleRewardCoordinator)
    coordinator.ledger = ledger
    coordinator.data = TibberBlockData({"vehicle_charging": SESSION_A})
    device = {"id": "vehicle1", "type": "vehicle", "name": "Jarvis"}
    sensors = {
        d.period: VehicleGridRewardSensor(coordinator, "entry1", device, d)
        for d in VEHICLE_GRID_REWARD_SENSORS
    }
    today = sensors["TODAY"]
    assert today.name == "Jarvis Grid Rewards Today"
    assert today.unique_id == "vehicle1_grid_rewards_today"
    assert today.device_info["identifiers"] == {(DOMAIN, "vehicle1")}

    with patch.object(dt_util, "now", return_value=_at(2026, 12, 27)):
        assert today.native_value == 0
        ledger.update(SESSION_A)
        assert today.native_value == 0.278
        assert sensors["WEEK"].native_value == 0.278
        assert sensors["MONTH"].native_value == 0.278
    assert today.native_unit_of_measurement == "EUR"
    assert today.extra_state_attributes == {
        "session_started_at": "2026-12-26T18:22:07+01:00",
        "session_grid_rewards": 0.278,
    }

    coordinator.data = None
    assert today.extra_state_attributes == {
        "session_started_at": None,
        "session_grid_rewards": None,
    }

"""Test BMW Wallbox coordinator."""

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

from ocpp.v201 import call, call_result
from ocpp.v201.enums import ChargingProfilePurposeEnumType, MessageTriggerEnumType
import pytest

from custom_components.bmw_wallbox.coordinator import (
    CONFIG_READ_DELAYS,
    OCPP_CALL_BACKSTOP_TIMEOUT,
    OCPP_RESPONSE_TIMEOUT,
    PROFILE_START_BACKDATE,
    RESUME_REPEAT_WINDOW,
    BMWWallboxCoordinator,
    WallboxChargePoint,
    _charging_needs_summary,
    _compute_live_current,
)


@pytest.fixture
def hass():
    """Mock HomeAssistant."""
    hass = MagicMock()
    hass.async_add_executor_job = AsyncMock(return_value=None)
    return hass


@pytest.fixture
def config():
    """Configuration for coordinator."""
    return {
        "port": 9000,
        "ssl_cert": "/ssl/fullchain.pem",
        "ssl_key": "/ssl/privkey.pem",
        "charge_point_id": "DE*BMW*TEST123",
        "rfid_token": "00000000000000",
        "max_current": 32,
    }


@pytest.fixture
def coordinator(hass, config):
    """Create coordinator."""
    return BMWWallboxCoordinator(hass, config)


@pytest.fixture
def mock_websocket():
    """Mock websocket."""
    ws = MagicMock()
    ws.request.path = "/DE*BMW*TEST123"
    return ws


@pytest.fixture
def charge_point(coordinator, mock_websocket):
    """Create charge point."""
    return WallboxChargePoint("DE*BMW*TEST123", mock_websocket, coordinator)


# ==============================================================================
# COORDINATOR INITIALIZATION TESTS
# ==============================================================================


async def test_coordinator_initialization(coordinator):
    """Test coordinator initializes with correct defaults."""
    assert coordinator.config["port"] == 9000
    assert coordinator.server is None
    assert coordinator.charge_point is None
    assert coordinator.current_transaction_id is None
    assert coordinator.data["connected"] is False
    assert coordinator.data["power"] == 0.0
    assert coordinator.data["charging_state"] == "Unknown"


async def test_coordinator_async_update_data(coordinator):
    """Test coordinator data update method."""
    coordinator.data["power"] = 5000.0

    result = await coordinator._async_update_data()

    assert result == coordinator.data
    assert result["power"] == 5000.0


# ==============================================================================
# OCPP MESSAGE HANDLER TESTS
# ==============================================================================


async def test_boot_notification_handler(charge_point):
    """Test BootNotification handler."""
    charging_station = {
        "model": "EIAW-E22KTSE6B04",
        "vendor_name": "BMW",
        "serial_number": "TEST123",
        "firmware_version": "1.0.0",
    }

    response = await charge_point.on_boot_notification(
        charging_station=charging_station, reason="PowerUp"
    )

    assert response.status == "Accepted"
    assert charge_point.coordinator.device_info["model"] == "EIAW-E22KTSE6B04"
    assert charge_point.coordinator.device_info["vendor"] == "BMW"
    assert charge_point.coordinator.device_info["serial_number"] == "TEST123"
    assert charge_point.coordinator.device_info["firmware_version"] == "1.0.0"


async def test_status_notification_handler(charge_point):
    """Test StatusNotification handler."""
    _response = await charge_point.on_status_notification(
        timestamp=datetime.utcnow().isoformat(),
        connector_status="Charging",
        evse_id=1,
        connector_id=1,
    )

    assert charge_point.coordinator.data["connector_status"] == "Charging"
    assert charge_point.coordinator.data["evse_id"] == 1
    assert charge_point.coordinator.data["connector_id"] == 1


async def test_heartbeat_handler(charge_point):
    """Test Heartbeat handler."""
    response = await charge_point.on_heartbeat()

    assert charge_point.coordinator.data["connected"] is True
    assert charge_point.coordinator.data["last_heartbeat"] is not None
    assert response.current_time is not None


# OCPP dateTime the wallbox can parse: UTC, 'Z' suffix, whole seconds.
_OCPP_DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


async def test_heartbeat_current_time_is_rfc3339_utc(charge_point):
    """currentTime must carry a 'Z' and no microseconds (OCPP dateTime)."""
    response = await charge_point.on_heartbeat()

    parsed = datetime.strptime(response.current_time, _OCPP_DATETIME_FORMAT)
    assert abs((datetime.now(UTC).replace(tzinfo=None) - parsed).total_seconds()) < 5


async def test_boot_notification_current_time_is_rfc3339_utc(charge_point):
    """BootNotification currentTime uses the same OCPP dateTime format."""
    response = await charge_point.on_boot_notification(
        charging_station={"model": "M", "vendor_name": "BMW"}, reason="PowerUp"
    )

    datetime.strptime(response.current_time, _OCPP_DATETIME_FORMAT)


async def test_meter_values_handler(charge_point):
    """Test MeterValues handler."""
    meter_value = [
        {
            "timestamp": datetime.utcnow().isoformat(),
            "sampled_value": [
                {
                    "measurand": "Power.Active.Import",
                    "value": "7200",
                    "phase": None,
                    "context": "Sample.Periodic",
                },
                {
                    "measurand": "Energy.Active.Import.Register",
                    "value": "25500",
                    "phase": None,
                    "context": "Sample.Periodic",
                },
            ],
        }
    ]

    _response = await charge_point.on_meter_values(evse_id=1, meter_value=meter_value)

    assert charge_point.coordinator.data["power"] == 7200.0
    assert charge_point.coordinator.data["energy_total"] == 25.5  # Converted to kWh


async def test_meter_values_current_phases(charge_point):
    """Test MeterValues with per-phase currents."""
    meter_value = [
        {
            "timestamp": datetime.utcnow().isoformat(),
            "sampled_value": [
                {"measurand": "Current.Import", "value": "10.5", "phase": "L1-N"},
                {"measurand": "Current.Import", "value": "11.2", "phase": "L2-N"},
                {"measurand": "Current.Import", "value": "9.8", "phase": "L3-N"},
            ],
        }
    ]

    await charge_point.on_meter_values(evse_id=1, meter_value=meter_value)

    assert charge_point.coordinator.data["current_l1"] == 10.5
    assert charge_point.coordinator.data["current_l2"] == 11.2
    assert charge_point.coordinator.data["current_l3"] == 9.8


async def test_meter_values_voltage_phases(charge_point):
    """Test MeterValues with per-phase voltages."""
    meter_value = [
        {
            "timestamp": datetime.utcnow().isoformat(),
            "sampled_value": [
                {"measurand": "Voltage", "value": "230", "phase": "L1-N"},
                {"measurand": "Voltage", "value": "231", "phase": "L2-N"},
                {"measurand": "Voltage", "value": "229", "phase": "L3-N"},
            ],
        }
    ]

    await charge_point.on_meter_values(evse_id=1, meter_value=meter_value)

    assert charge_point.coordinator.data["voltage_l1"] == 230.0
    assert charge_point.coordinator.data["voltage_l2"] == 231.0
    assert charge_point.coordinator.data["voltage_l3"] == 229.0


async def test_transaction_event_handler(charge_point):
    """Test TransactionEvent handler."""
    transaction_info = {
        "transaction_id": "test-tx-123",
        "charging_state": "Charging",
    }

    meter_value = [
        {
            "sampled_value": [
                {"measurand": "Power.Active.Import", "value": "7000"},
            ]
        }
    ]

    _response = await charge_point.on_transaction_event(
        event_type="Updated",
        timestamp=datetime.utcnow().isoformat(),
        trigger_reason="MeterValuePeriodic",
        seq_no=5,
        transaction_info=transaction_info,
        meter_value=meter_value,
    )

    assert charge_point.coordinator.data["transaction_id"] == "test-tx-123"
    assert charge_point.coordinator.data["charging_state"] == "Charging"
    assert charge_point.coordinator.data["power"] == 7000.0
    assert charge_point.coordinator.data["event_type"] == "Updated"
    assert charge_point.coordinator.data["trigger_reason"] == "MeterValuePeriodic"
    assert charge_point.coordinator.data["sequence_number"] == 5


async def test_transaction_event_calculates_current(charge_point):
    """Test TransactionEvent calculates current from power when not reported."""
    transaction_info = {
        "transaction_id": "test-tx-123",
        "charging_state": "Charging",
    }

    meter_value = [
        {
            "sampled_value": [
                {"measurand": "Power.Active.Import", "value": "7200"},  # 7200W
            ]
        }
    ]

    # Initialize with no current but voltage will be assumed as 230V
    charge_point.coordinator.data["current"] = 0
    charge_point.coordinator.data["voltage"] = 0
    charge_point.coordinator.data["phases_used"] = 1

    await charge_point.on_transaction_event(
        event_type="Updated",
        timestamp=datetime.utcnow().isoformat(),
        trigger_reason="MeterValuePeriodic",
        seq_no=5,
        transaction_info=transaction_info,
        meter_value=meter_value,
    )

    # Should calculate: I = 7200W / 230V ≈ 31.3A
    assert charge_point.coordinator.data["current"] is not None
    assert 31 <= charge_point.coordinator.data["current"] <= 32


async def test_transaction_event_derives_connector_status(charge_point):
    """Test TransactionEvent derives connector status from charging state."""
    transaction_info = {
        "transaction_id": "test-tx-123",
        "charging_state": "Charging",
    }

    charge_point.coordinator.data["connector_status"] = "Unknown"

    await charge_point.on_transaction_event(
        event_type="Updated",
        timestamp=datetime.utcnow().isoformat(),
        trigger_reason="ChargingStateChanged",
        seq_no=1,
        transaction_info=transaction_info,
    )

    assert charge_point.coordinator.data["connector_status"] == "Occupied"


async def test_notify_report_handler(charge_point):
    """Test NotifyReport handler."""
    response = await charge_point.on_notify_report(
        request_id=123,
        seq_no=1,
        generated_at=datetime.utcnow().isoformat(),
        report_data=[],
    )

    # Should not raise exception
    assert response is not None


async def test_security_event_notification_handler(charge_point):
    """Test SecurityEventNotification handler."""
    response = await charge_point.on_security_event_notification(
        type="SettingSystemTime",
        timestamp=datetime.utcnow().isoformat(),
    )

    # Should not raise exception
    assert response is not None


async def test_notify_event_handler(charge_point):
    """Test NotifyEvent handler.

    Some wallboxes send NotifyEvent frequently. The handler accepts it
    to prevent NotImplementedError spam in logs.
    """
    response = await charge_point.on_notify_event(
        generated_at=datetime.utcnow().isoformat(),
        seq_no=1,
        event_data=[
            {
                "event_id": 1,
                "timestamp": datetime.utcnow().isoformat(),
                "trigger": "Alerting",
                "actual_value": "true",
                "component": {"name": "Connector", "evse": {"id": 1}},
                "variable": {"name": "Available"},
            }
        ],
    )

    # Should not raise exception
    assert response is not None


async def test_notify_ev_charging_needs_handler(charge_point):
    """Test NotifyEVChargingNeeds handler (issue #14).

    BMW Wallbox Plus Gen 4 (Delta) sends NotifyEVChargingNeeds during the EV
    charging negotiation. The handler must accept it; otherwise the ocpp library
    raises NotImplementedError, breaking the message pump and stopping
    SetChargingProfile from being applied.
    """
    response = await charge_point.on_notify_ev_charging_needs(
        evse_id=1,
        charging_needs={
            "requested_energy_transfer": "AC_single_phase",
            "ac_charging_parameters": {
                "energy_amount": 10000,
                "ev_min_current": 6,
                "ev_max_current": 16,
                "ev_max_voltage": 230,
            },
        },
    )

    # Should not raise exception and must return an Accepted status
    assert response is not None
    assert response.status == "Accepted"


async def test_notify_charging_limit_handler(charge_point):
    """Test NotifyChargingLimit handler (issue #14).

    The BMW/Delta Gen 4 firmware sends NotifyChargingLimit (e.g. with
    chargingLimitSource 'SO') even when no car is charging. Without a handler
    the ocpp library raises NotImplementedError and floods the HA log with
    KeyError: 'NotifyChargingLimit'.
    """
    response = await charge_point.on_notify_charging_limit(
        charging_limit={"charging_limit_source": "SO"},
    )

    assert response is not None
    assert isinstance(response, call_result.NotifyChargingLimit)


async def test_cleared_charging_limit_handler(charge_point):
    """Test ClearedChargingLimit handler (issue #14 - counterpart message)."""
    response = await charge_point.on_cleared_charging_limit(
        charging_limit_source="SO",
        evse_id=1,
    )

    assert response is not None
    assert isinstance(response, call_result.ClearedChargingLimit)


# ==============================================================================
# COMMAND TESTS
# ==============================================================================


async def test_async_start_charging_already_charging(coordinator):
    """Test start charging when already charging."""
    coordinator.charge_point = MagicMock()
    coordinator.data["charging_state"] = "Charging"
    coordinator.data["power"] = 7000.0

    result = await coordinator.async_start_charging()

    assert result["success"] is True
    assert result["action"] == "already_charging"


async def test_async_start_charging_with_transaction(coordinator):
    """Test start charging resumes existing transaction."""
    coordinator.charge_point = MagicMock()
    coordinator.current_transaction_id = "test-tx-123"
    coordinator.data["charging_state"] = "SuspendedEVSE"
    coordinator.data["power"] = 0

    # Mock the resume method
    coordinator.async_resume_charging = AsyncMock(
        return_value={"success": True, "message": "Resumed"}
    )

    result = await coordinator.async_start_charging()

    assert result["success"] is True
    assert result["action"] == "resumed"
    coordinator.async_resume_charging.assert_called_once()


async def test_async_start_charging_new_transaction(coordinator):
    """Test start charging creates new transaction."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock()

    # Mock the response
    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_response.transaction_id = "new-tx-456"
    mock_charge_point.call.return_value = mock_response

    coordinator.charge_point = mock_charge_point
    coordinator.current_transaction_id = None

    result = await coordinator.async_start_charging()

    assert result["success"] is True
    assert result["action"] == "started"
    assert coordinator.current_transaction_id == "new-tx-456"


async def test_async_start_charging_no_wallbox(coordinator):
    """Test start charging fails when wallbox not connected."""
    coordinator.charge_point = None

    result = await coordinator.async_start_charging()

    assert result["success"] is False
    assert "not connected" in result["message"]


async def test_async_pause_charging(coordinator):
    """Test pause charging."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock()

    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_charge_point.call.return_value = mock_response

    coordinator.charge_point = mock_charge_point
    coordinator.current_transaction_id = "test-tx-123"
    coordinator.data["power"] = 7000.0

    result = await coordinator.async_pause_charging()

    assert result["success"] is True
    assert "paused" in result["message"].lower()


async def test_async_pause_charging_already_paused(coordinator):
    """Test pause charging when already paused."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock()

    # Mock GetTransactionStatus response for refresh_transaction_id
    mock_response = MagicMock()
    mock_response.ongoing_indicator = True
    mock_charge_point.call.return_value = mock_response

    coordinator.charge_point = mock_charge_point
    coordinator.current_transaction_id = "test-tx-123"
    coordinator.data["power"] = 0

    result = await coordinator.async_pause_charging()

    assert result["success"] is True
    assert "already paused" in result["message"].lower()


async def test_async_pause_charging_rejected_never_reboots(coordinator):
    """A rejected pause reports failure and NEVER reboots the wallbox.

    An automatic reboot is a sledgehammer, not a fix: the integration must
    surface the rejection and leave recovery to the manual Reboot button.
    """
    mock_charge_point = MagicMock()

    reset_calls = []

    async def mock_call(request):
        if type(request).__name__ == "Reset":
            reset_calls.append(request)
        mock_resp = MagicMock()
        if type(request).__name__ == "SetChargingProfile":
            mock_resp.status = "Rejected"
            mock_resp.status_info = None
        else:
            mock_resp.status = "Accepted"
        return mock_resp

    mock_charge_point.call = mock_call
    coordinator.charge_point = mock_charge_point
    coordinator.current_transaction_id = "test-tx-123"
    coordinator.data["power"] = 7000.0

    result = await coordinator.async_pause_charging()

    assert result["success"] is False
    assert result["action"] == "failed"
    assert "rejected" in result["message"].lower()
    assert reset_calls == []  # no automatic reboot


async def test_async_pause_charging_timeout_never_reboots(coordinator):
    """A timed-out pause reports failure and NEVER reboots the wallbox."""
    mock_charge_point = MagicMock()

    reset_calls = []

    async def mock_call(request):
        if type(request).__name__ == "Reset":
            reset_calls.append(request)
            mock_resp = MagicMock()
            mock_resp.status = "Accepted"
            return mock_resp
        if type(request).__name__ == "SetChargingProfile":
            raise TimeoutError("Connection timed out")
        mock_resp = MagicMock()
        mock_resp.status = "Accepted"
        return mock_resp

    mock_charge_point.call = mock_call
    coordinator.charge_point = mock_charge_point
    coordinator.current_transaction_id = "test-tx-123"
    coordinator.data["power"] = 7000.0

    result = await coordinator.async_pause_charging()

    assert result["success"] is False
    assert "timed out" in result["message"].lower()
    assert reset_calls == []  # no automatic reboot


async def test_async_resume_charging(coordinator):
    """Test resume charging."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock()

    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_charge_point.call.return_value = mock_response

    coordinator.charge_point = mock_charge_point
    coordinator.current_transaction_id = "test-tx-123"

    # Patch create_task to avoid lingering tasks from delayed_refresh
    with patch("asyncio.create_task"):
        result = await coordinator.async_resume_charging(32.0)

    assert result["success"] is True
    assert "resumed" in result["message"].lower()


async def test_async_stop_charging(coordinator):
    """Test stop charging calls pause."""
    coordinator.async_pause_charging = AsyncMock(
        return_value={"success": True, "message": "Paused"}
    )

    result = await coordinator.async_stop_charging()

    assert result["success"] is True
    coordinator.async_pause_charging.assert_called_once()


async def test_async_reset_wallbox(coordinator):
    """Test reset wallbox."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock()

    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_charge_point.call.return_value = mock_response

    coordinator.charge_point = mock_charge_point
    coordinator.current_transaction_id = "test-tx-123"

    result = await coordinator.async_reset_wallbox()

    assert result["success"] is True
    assert "reset" in result["message"].lower() or "reboot" in result["message"].lower()
    assert coordinator.current_transaction_id is None


async def test_async_set_current_limit(coordinator):
    """Test set current limit."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock()

    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_charge_point.call.return_value = mock_response

    coordinator.charge_point = mock_charge_point
    coordinator.current_transaction_id = "test-tx-123"

    result = await coordinator.async_set_current_limit(16.0)

    assert result is True


async def test_async_set_current_limit_no_transaction(coordinator):
    """Without a transaction the limit is still set via TxDefaultProfile (#15)."""
    mock_charge_point = MagicMock()
    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_charge_point.call = AsyncMock(return_value=mock_response)

    coordinator.charge_point = mock_charge_point
    coordinator.current_transaction_id = None

    result = await coordinator.async_set_current_limit(16.0)

    assert result is True
    purposes = _profile_purposes(mock_charge_point.call)
    assert purposes == [ChargingProfilePurposeEnumType.tx_default_profile]


async def test_async_trigger_meter_values(coordinator):
    """Test trigger meter values."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock()

    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_charge_point.call.return_value = mock_response

    coordinator.charge_point = mock_charge_point

    result = await coordinator.async_trigger_meter_values()

    assert result is True


async def test_async_set_led_brightness(coordinator):
    """Test set LED brightness."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock()

    mock_response = MagicMock()
    mock_response.set_variable_result = [{"attribute_status": "Accepted"}]
    mock_charge_point.call.return_value = mock_response

    coordinator.charge_point = mock_charge_point

    result = await coordinator.async_set_led_brightness(50)

    assert result is True


async def test_async_set_led_brightness_clamps_value(coordinator):
    """Test LED brightness is clamped to 0-100 range."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock()

    mock_response = MagicMock()
    mock_response.set_variable_result = [{"attribute_status": "Accepted"}]
    mock_charge_point.call.return_value = mock_response

    coordinator.charge_point = mock_charge_point

    # Test clamping
    result = await coordinator.async_set_led_brightness(150)  # Should clamp to 100
    assert result is True

    result = await coordinator.async_set_led_brightness(-10)  # Should clamp to 0
    assert result is True


# ==============================================================================
# ERROR HANDLING TESTS
# ==============================================================================


async def test_start_charging_timeout(coordinator):
    """Test start charging handles timeout."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock(side_effect=TimeoutError())

    coordinator.charge_point = mock_charge_point
    coordinator.current_transaction_id = None

    result = await coordinator.async_start_charging()

    assert result["success"] is False
    assert "timed out" in result["message"].lower()


async def test_rfid_token_is_never_logged(coordinator, caplog):
    """The RFID token stays out of the log: users post their logs in issues."""
    token = "04A1B2C3D4E5F6"
    coordinator.config["rfid_token"] = token
    coordinator.charge_point = MagicMock()
    coordinator.charge_point.call = AsyncMock(side_effect=TimeoutError())
    coordinator.current_transaction_id = None

    with (
        caplog.at_level(logging.DEBUG),
        patch("custom_components.bmw_wallbox.coordinator.ssl.SSLContext"),
        patch(
            "custom_components.bmw_wallbox.coordinator.websockets.serve",
            new=AsyncMock(),
        ),
    ):
        await coordinator.async_start_server()
        await coordinator.async_start_charging()

    sent = coordinator.charge_point.call.call_args.args[0]
    assert sent.id_token.id_token == token
    assert "RFID token: configured" in caplog.text
    assert token[:4] not in caplog.text
    assert token[-4:] not in caplog.text


async def test_pause_charging_timeout(coordinator):
    """Test pause charging handles timeout."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock(side_effect=TimeoutError())

    coordinator.charge_point = mock_charge_point
    coordinator.current_transaction_id = "test-tx-123"
    coordinator.data["power"] = 7000.0

    result = await coordinator.async_pause_charging()

    assert result["success"] is False
    assert "timed out" in result["message"].lower()


async def test_resume_charging_timeout(coordinator):
    """Test resume charging handles timeout."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock(side_effect=TimeoutError())

    coordinator.charge_point = mock_charge_point
    coordinator.current_transaction_id = "test-tx-123"

    result = await coordinator.async_resume_charging(32.0)

    assert result["success"] is False
    assert "timed out" in result["message"].lower()


async def test_trigger_meter_values_error(coordinator):
    """Test trigger meter values handles errors."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock(side_effect=Exception("Test error"))

    coordinator.charge_point = mock_charge_point

    result = await coordinator.async_trigger_meter_values()

    assert result is False


# ==============================================================================
# LIVE CURRENT CALCULATION TESTS (issue #15 - stale Current sensor)
# ==============================================================================


def test_compute_live_current_direct_total_last_resort():
    """A directly reported total is used only when nothing else is available."""
    assert _compute_live_current({}, 14.0, 0, 0, 1) == 14.0


def test_compute_live_current_phase_beats_stale_total():
    """Per-phase reading wins over a stale non-phased total (issue #15).

    The Delta firmware keeps reporting a frozen non-phased Current.Import (e.g.
    30.4 from before the limit was applied) while the per-phase reading tracks
    the real current. The per-phase value must win.
    """
    data = {"current_l1": 9.38, "current_l2": 0, "current_l3": 0}
    assert _compute_live_current(data, 30.37, 2087, 230, 1) == 9.4


def test_compute_live_current_power_beats_stale_total():
    """Power-derived value wins over a stale non-phased total too."""
    assert _compute_live_current({}, 30.37, 2300, 230, 1) == 10.0


def test_compute_live_current_single_phase_average():
    """Single-phase current comes from the active phase, not stale total."""
    data = {"current_l1": 9.0, "current_l2": 0, "current_l3": 0}
    assert _compute_live_current(data, None, 2080, 230, 1) == 9.0


def test_compute_live_current_three_phase_average():
    """Three-phase balanced current is the per-phase value."""
    data = {"current_l1": 16.0, "current_l2": 16.0, "current_l3": 16.0}
    assert _compute_live_current(data, None, 11000, 230, 3) == 16.0


def test_compute_live_current_derived_from_power_single_phase():
    """Falls back to P/V when no phase currents are reported."""
    assert _compute_live_current({}, None, 2300, 230, 1) == 10.0


def test_compute_live_current_derived_from_power_three_phase():
    """Three-phase derivation uses sqrt(3)."""
    assert _compute_live_current({}, None, 11000, 230, 3) == 27.6


def test_compute_live_current_none_when_no_data():
    """Returns None when there is nothing to compute from."""
    assert _compute_live_current({}, None, 0, 0, 1) is None


async def test_meter_values_current_not_stale(charge_point):
    """Current sensor must refresh from phases, not stick at an old total.

    Regression for issue #15: once a stale total was stored it was never
    recomputed, so the Current sensor stayed frozen while power dropped.
    """
    data = charge_point.coordinator.data
    # Simulate a previously-stored stale total current.
    data["current"] = 30.4

    # The wallbox keeps sending a frozen non-phased total (30.4) alongside a
    # fresh per-phase reading (9.0) - exactly what was seen live.
    meter_value = [
        {
            "timestamp": datetime.utcnow().isoformat(),
            "sampled_value": [
                {"measurand": "Power.Active.Import", "value": "2080"},
                {"measurand": "Current.Import", "value": "30.4"},
                {"measurand": "Current.Import", "value": "9.0", "phase": "L1"},
            ],
        }
    ]

    await charge_point.on_meter_values(evse_id=1, meter_value=meter_value)

    # Should reflect the fresh per-phase reading, not the stale non-phased 30.4
    assert data["current_l1"] == 9.0
    assert data["current"] == 9.0


async def test_transaction_event_ended_resets_live_readings(charge_point):
    """When the session ends, live readings must reset (issue #15)."""
    data = charge_point.coordinator.data
    data["current"] = 16.0
    data["power"] = 3680.0
    data["current_l1"] = 16.0

    await charge_point.on_transaction_event(
        event_type="Ended",
        timestamp=datetime.utcnow().isoformat(),
        trigger_reason="EVCommunicationLost",
        seq_no=99,
        transaction_info={"transaction_id": "tx-1", "charging_state": "Available"},
    )

    assert data["current"] == 0
    assert data["power"] == 0
    assert data["current_l1"] == 0


async def test_paused_session_end_restores_default_limit(coordinator):
    """A session that ends paused must not leave 0 A for the next one (issue #36)."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock(return_value=MagicMock(status="Accepted"))
    coordinator.charge_point = mock_charge_point
    coordinator.current_transaction_id = "tx-1"
    coordinator.data["power"] = 7000.0
    coordinator.data["current_limit"] = 16

    await coordinator.async_pause_charging()
    assert coordinator._pause_profile_installed is True
    paused = _set_profile_messages(mock_charge_point.call)[-1].charging_profile
    assert paused.charging_schedule[0].charging_schedule_period[0].limit == 0.0

    charge_point = WallboxChargePoint("CP", MagicMock(), coordinator)
    await charge_point.on_transaction_event(
        event_type="Ended",
        timestamp=datetime.utcnow().isoformat(),
        trigger_reason="EVCommunicationLost",
        seq_no=99,
        transaction_info={"transaction_id": "tx-1", "charging_state": "Idle"},
    )
    for _ in range(5):
        await asyncio.sleep(0)

    restored = _set_profile_messages(mock_charge_point.call)[-1].charging_profile
    assert restored.id == 998
    assert restored.charging_profile_purpose == "TxDefaultProfile"
    assert restored.charging_schedule[0].charging_schedule_period[0].limit == 16.0
    assert coordinator._pause_profile_installed is False


async def test_unpaused_session_end_sends_no_profile(coordinator):
    """A session that ends while not paused sends nothing new (issue #36)."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock(return_value=MagicMock(status="Accepted"))
    coordinator.charge_point = mock_charge_point

    charge_point = WallboxChargePoint("CP", MagicMock(), coordinator)
    await charge_point.on_transaction_event(
        event_type="Ended",
        timestamp=datetime.utcnow().isoformat(),
        trigger_reason="EVCommunicationLost",
        seq_no=99,
        transaction_info={"transaction_id": "tx-1", "charging_state": "Idle"},
    )
    for _ in range(5):
        await asyncio.sleep(0)

    assert _set_profile_messages(mock_charge_point.call) == []


async def test_resume_clears_pause_flag(coordinator):
    """Resuming replaces the 0 A profile, so a later end sends nothing (issue #36)."""
    mock_charge_point = MagicMock()
    mock_charge_point.call = AsyncMock(return_value=MagicMock(status="Accepted"))
    coordinator.charge_point = mock_charge_point
    coordinator.current_transaction_id = "tx-1"
    coordinator.data["power"] = 7000.0

    await coordinator.async_pause_charging()
    # Patch create_task to avoid lingering tasks from delayed_refresh
    with patch("asyncio.create_task"):
        await coordinator.async_resume_charging(10)

    assert coordinator._pause_profile_installed is False


async def test_pause_and_resume_send_no_clear_charging_profile(coordinator):
    """Pause and resume replace id 998 in place, never clear-all first (issue #14).

    They were the only paths that wiped every profile mid-session before
    installing a new one, and the lockout seen on 2.0.2 followed a pause and a
    resume. Both now send exactly one SetChargingProfile, like a limit change.
    """
    mock_cp = MagicMock()
    mock_cp.call = AsyncMock(return_value=MagicMock(status="Accepted"))
    coordinator.charge_point = mock_cp
    coordinator.current_transaction_id = "tx-1"
    coordinator.data["power"] = 7000.0
    coordinator.data["charging_state"] = "Charging"
    coordinator.async_trigger_meter_values = AsyncMock(return_value=True)

    assert (await coordinator.async_pause_charging())["success"] is True
    with patch("asyncio.create_task"):
        assert (await coordinator.async_resume_charging(16))["success"] is True

    sent = [type(c.args[0]).__name__ for c in mock_cp.call.call_args_list]
    assert sent == ["SetChargingProfile", "SetChargingProfile"]
    profiles = [m.charging_profile for m in _set_profile_messages(mock_cp.call)]
    assert [p.id for p in profiles] == [998, 998]
    assert [
        p.charging_schedule[0].charging_schedule_period[0].limit for p in profiles
    ] == [0.0, 16.0]


# ==============================================================================
# CURRENT LIMIT TIMING TESTS (issue #15 - startup overshoot)
# ==============================================================================


def _set_profile_messages(mock_call):
    """Return the SetChargingProfile payloads sent (skips e.g. Clear calls)."""
    return [
        c.args[0]
        for c in mock_call.call_args_list
        if hasattr(c.args[0], "charging_profile")
    ]


def _profile_purposes(mock_call):
    """Extract the charging_profile_purpose of every SetChargingProfile sent."""
    return [
        msg.charging_profile.charging_profile_purpose
        for msg in _set_profile_messages(mock_call)
    ]


async def test_set_current_limit_sends_only_txdefault_no_clear_no_refresh(coordinator):
    """A limit change sends ONE TxDefaultProfile - never a TxProfile (issue #25).

    A transaction-bound TxProfile gets stuck to a faulted transaction on the
    Delta firmware and orphans mid-session control (ClearChargingProfile returns
    "Unknown", a duplicate is Rejected). We install only a TxDefaultProfile, so
    there is no GetTransactionStatus refresh and no ClearChargingProfile first.
    """
    mock_cp = MagicMock()
    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_cp.call = AsyncMock(return_value=mock_response)
    coordinator.charge_point = mock_cp
    coordinator.current_transaction_id = "tx-123"

    assert await coordinator.async_set_current_limit(13.0) is True

    sent = [type(c.args[0]).__name__ for c in mock_cp.call.call_args_list]
    assert "GetTransactionStatus" not in sent
    assert "ClearChargingProfile" not in sent
    assert sent == ["SetChargingProfile"]
    # A single TxDefaultProfile, never a transaction-bound TxProfile.
    assert _profile_purposes(mock_cp.call) == [
        ChargingProfilePurposeEnumType.tx_default_profile,
    ]


async def test_set_current_limit_survives_cancellation(coordinator):
    """A cancelled service call must not abort the profile sequence.

    HA cancels in-flight service calls when a ``mode: restart`` automation
    re-triggers. An abort between ClearChargingProfile and SetChargingProfile
    left the wallbox with no profile at all and orphaned the late reply in the
    ocpp response queue. The shielded sequence must run to completion even
    when the caller is cancelled mid-flight.
    """
    release = asyncio.Event()
    mock_response = MagicMock()
    mock_response.status = "Accepted"

    async def slow_call(payload):
        await release.wait()
        return mock_response

    mock_cp = MagicMock()
    mock_cp.call = AsyncMock(side_effect=slow_call)
    coordinator.charge_point = mock_cp
    coordinator.current_transaction_id = "tx-123"

    task = asyncio.create_task(coordinator.async_set_current_limit(13.0))
    # Let the sequence start and block on the first (Clear) call, then cancel
    # the caller - exactly what HA does to the running automation action.
    await asyncio.sleep(0)
    while not mock_cp.call.call_args_list:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Unblock the wallbox replies; the shielded sequence must still finish.
    release.set()
    async with asyncio.timeout(1):
        while coordinator.data.get("current_limit") != 13.0:
            await asyncio.sleep(0)

    sent = [type(c.args[0]).__name__ for c in mock_cp.call.call_args_list]
    assert sent == ["SetChargingProfile"]
    assert _profile_purposes(mock_cp.call) == [
        ChargingProfilePurposeEnumType.tx_default_profile,
    ]


async def test_set_current_limit_sequences_do_not_interleave(coordinator):
    """A shielded sequence that outlived its caller must finish before the next.

    Without sequence-level serialisation, the newer SetChargingProfile reuses
    ids 999/998 without a Clear in between and the Delta firmware rejects it
    as a duplicate - the newest limit would silently fail to apply.
    """
    release = asyncio.Event()
    mock_response = MagicMock()
    mock_response.status = "Accepted"

    async def slow_call(payload):
        await release.wait()
        return mock_response

    mock_cp = MagicMock()
    mock_cp.call = AsyncMock(side_effect=slow_call)
    coordinator.charge_point = mock_cp
    coordinator.current_transaction_id = "tx-123"

    # First limit change gets cancelled mid-Clear (automation restart) ...
    task1 = asyncio.create_task(coordinator.async_set_current_limit(15.0))
    await asyncio.sleep(0)
    while not mock_cp.call.call_args_list:
        await asyncio.sleep(0)
    task1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task1

    # ... and the restarted automation immediately requests a new limit.
    task2 = asyncio.create_task(coordinator.async_set_current_limit(19.0))
    await asyncio.sleep(0)
    release.set()
    assert await task2 is True

    # Old sequence ran to completion first, then the new one - no interleaving.
    sent = [type(c.args[0]).__name__ for c in mock_cp.call.call_args_list]
    assert sent == ["SetChargingProfile", "SetChargingProfile"]
    limits = [
        msg.charging_profile.charging_schedule[0].charging_schedule_period[0].limit
        for msg in _set_profile_messages(mock_cp.call)
    ]
    assert limits == [15.0, 19.0]
    assert coordinator.data["current_limit"] == 19.0


async def test_set_current_limit_no_clear_without_transaction(coordinator):
    """Without a session there is nothing to clear - TxDefault goes out alone."""
    mock_cp = MagicMock()
    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_cp.call = AsyncMock(return_value=mock_response)
    coordinator.charge_point = mock_cp
    coordinator.current_transaction_id = None

    assert await coordinator.async_set_current_limit(10.0) is True

    sent = [type(c.args[0]).__name__ for c in mock_cp.call.call_args_list]
    assert sent == ["SetChargingProfile"]


async def test_set_current_limit_profiles_use_stack_level_zero(coordinator):
    """The single TxDefaultProfile the slider sends uses stack_level=0.

    Delta firmware with ChargingProfileMaxStackLevel=0 rejects any profile at a
    higher stack level.
    """
    mock_cp = MagicMock()
    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_cp.call = AsyncMock(return_value=mock_response)
    coordinator.charge_point = mock_cp
    coordinator.current_transaction_id = "tx-123"

    assert await coordinator.async_set_current_limit(13.0) is True

    stack_levels = [
        msg.charging_profile.stack_level for msg in _set_profile_messages(mock_cp.call)
    ]
    assert stack_levels == [0]


async def test_set_current_limit_sends_tx_default_profile(coordinator):
    """During a session ONLY a TxDefaultProfile is sent - never a TxProfile."""
    mock_cp = MagicMock()
    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_cp.call = AsyncMock(return_value=mock_response)
    coordinator.charge_point = mock_cp
    coordinator.current_transaction_id = "tx-123"

    result = await coordinator.async_set_current_limit(13.0)

    assert result is True
    purposes = _profile_purposes(mock_cp.call)
    assert purposes == [ChargingProfilePurposeEnumType.tx_default_profile]
    assert ChargingProfilePurposeEnumType.tx_profile not in purposes
    assert coordinator.data["current_limit"] == 13.0


async def test_rejected_txdefault_logs_real_reason_not_false_claim(coordinator, caplog):
    """A rejected TxDefaultProfile must report the rejection, not a false claim.

    Before v2.0.0 a rejected TxDefaultProfile was logged as "the per-session
    profile still applies" - false since only a TxDefaultProfile is sent now.
    The rejection must surface the wallbox's own reason (issue #14).
    """
    mock_cp = MagicMock()
    mock_response = MagicMock()
    mock_response.status = "Rejected"
    mock_response.status_info = {
        "reason_code": "InvalidSchedule",
        "additional_info": "nope",
    }
    mock_cp.call = AsyncMock(return_value=mock_response)
    coordinator.charge_point = mock_cp
    coordinator.current_transaction_id = "tx-123"

    with caplog.at_level(logging.WARNING):
        result = await coordinator.async_set_current_limit(13.0)

    assert result is False
    assert "still applies" not in caplog.text
    assert "rejected by wallbox" in caplog.text
    assert "InvalidSchedule" in caplog.text


async def test_set_current_limit_without_transaction_uses_default_only(coordinator):
    """Without an active session the TxDefaultProfile alone still sets the limit."""
    mock_cp = MagicMock()
    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_cp.call = AsyncMock(return_value=mock_response)
    coordinator.charge_point = mock_cp
    coordinator.current_transaction_id = None

    result = await coordinator.async_set_current_limit(10.0)

    assert result is True
    purposes = _profile_purposes(mock_cp.call)
    assert purposes == [ChargingProfilePurposeEnumType.tx_default_profile]
    assert coordinator.data["current_limit"] == 10.0


async def test_set_current_limit_no_wallbox(coordinator):
    """Setting the limit fails cleanly when the wallbox is not connected."""
    coordinator.charge_point = None

    result = await coordinator.async_set_current_limit(16.0)

    assert result is False


def _start_schedules(mock_call):
    return [
        datetime.strptime(
            msg.charging_profile.charging_schedule[0].start_schedule,
            _OCPP_DATETIME_FORMAT,
        ).replace(tzinfo=UTC)
        for msg in _set_profile_messages(mock_call)
    ]


async def test_limit_profile_start_is_backdated(coordinator):
    """A limit profile starts in the past so a lagging wallbox clock applies it now.

    Anchored at the CSMS "now", the Delta (clock ~54 s behind) only applied the
    new limit once its clock caught up and charged at its install maximum until
    then - every limit change overshot to 25 A for about a minute.
    """
    mock_cp = MagicMock()
    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_cp.call = AsyncMock(return_value=mock_response)
    coordinator.charge_point = mock_cp

    before = datetime.now(UTC)
    assert await coordinator.async_set_current_limit(10.0) is True

    (start,) = _start_schedules(mock_cp.call)
    assert start <= before - PROFILE_START_BACKDATE + timedelta(seconds=1)
    assert start >= before - PROFILE_START_BACKDATE - timedelta(seconds=5)


async def test_pause_profile_start_is_backdated(coordinator):
    """The 0 A pause profile must take effect at once, not ~1 min later."""
    mock_cp = MagicMock()
    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_cp.call = AsyncMock(return_value=mock_response)
    coordinator.charge_point = mock_cp
    coordinator.current_transaction_id = "tx-1"
    coordinator.data["power"] = 7000
    coordinator.data["charging_state"] = "Charging"
    coordinator.async_trigger_meter_values = AsyncMock(return_value=True)

    before = datetime.now(UTC)
    result = await coordinator.async_pause_charging()

    assert result["success"] is True
    (start,) = _start_schedules(mock_cp.call)
    assert start <= before - PROFILE_START_BACKDATE + timedelta(seconds=1)


async def test_apply_limit_on_transaction_start(coordinator):
    """A starting transaction triggers an immediate limit push (issue #15)."""
    coordinator.charge_point = MagicMock()
    coordinator.data["current_limit"] = 13.0
    coordinator.async_set_current_limit = AsyncMock(return_value=True)

    await coordinator.async_apply_limit_on_transaction_start()

    coordinator.async_set_current_limit.assert_called_once_with(13.0)


async def test_apply_default_limit_on_connect_skips_active_transaction(coordinator):
    """On reconnect with a live session, do NOT re-push the TxDefaultProfile.

    The wallbox keeps the profile it accepted before the OCPP reconnect, and
    the Delta Gen 4 firmware rejects this post-reconnect re-push mid-session
    (issue #14). Re-pushing is both redundant and a guaranteed Rejected.
    """
    coordinator.charge_point = MagicMock()
    coordinator.current_transaction_id = "tx-live"
    coordinator.data["current_limit"] = 10.0
    sent = AsyncMock(return_value=True)
    coordinator._send_charging_profile = sent
    coordinator.async_get_composite_schedule = AsyncMock(return_value=10.0)

    with patch("asyncio.sleep", new=AsyncMock()):
        await coordinator._apply_default_limit_on_connect()

    sent.assert_not_called()


async def test_reconnect_into_session_adopts_enforced_limit(coordinator):
    """After a reconnect into a running session the slider shows the box limit.

    current_limit is reset to the configured maximum on (re)start; without
    adopting the enforced limit the slider claims a limit the car is not on.
    """
    coordinator.charge_point = MagicMock()
    coordinator.current_transaction_id = "tx-live"
    coordinator.data["current_limit"] = 32
    coordinator._send_charging_profile = AsyncMock(return_value=True)
    coordinator.async_get_composite_schedule = AsyncMock(return_value=25.0)

    with patch("asyncio.sleep", new=AsyncMock()):
        await coordinator._apply_default_limit_on_connect()

    coordinator._send_charging_profile.assert_not_called()
    assert coordinator.data["current_limit"] == 25


async def test_reconnect_into_paused_session_keeps_limit(coordinator):
    """A 0 A (paused) schedule is a pause, not a limit to adopt."""
    coordinator.charge_point = MagicMock()
    coordinator.current_transaction_id = "tx-live"
    coordinator.data["current_limit"] = 16
    coordinator._send_charging_profile = AsyncMock(return_value=True)
    coordinator.async_get_composite_schedule = AsyncMock(return_value=0.0)

    with patch("asyncio.sleep", new=AsyncMock()):
        await coordinator._apply_default_limit_on_connect()

    assert coordinator.data["current_limit"] == 16


async def test_reconnect_keeps_limit_requested_before_recovery(coordinator):
    """A limit requested before the session was recovered is not overwritten."""
    coordinator.charge_point = MagicMock()
    coordinator.current_transaction_id = "tx-live"
    coordinator.data["current_limit"] = 6
    coordinator.limit_pending = True
    coordinator.async_get_composite_schedule = AsyncMock(return_value=25.0)

    with patch("asyncio.sleep", new=AsyncMock()):
        await coordinator._apply_default_limit_on_connect()

    coordinator.async_get_composite_schedule.assert_not_called()
    assert coordinator.data["current_limit"] == 6


async def test_poll_sends_limit_requested_before_recovery(coordinator):
    """The poll sends a pending limit once the session is known."""
    coordinator.charge_point = MagicMock()
    coordinator.data["connected"] = True
    coordinator.current_transaction_id = "tx-live"
    coordinator.data["current_limit"] = 6
    coordinator.limit_pending = True
    coordinator.async_set_current_limit = AsyncMock(return_value=True)
    coordinator.async_trigger_meter_values = AsyncMock(return_value=True)
    coordinator.async_get_composite_schedule = AsyncMock(return_value=6.0)

    await coordinator._async_update_data()

    coordinator.async_set_current_limit.assert_called_once_with(6)
    assert coordinator.limit_pending is False


async def test_poll_pending_limit_rejected_adopts_enforced(coordinator):
    """A rejected pending limit is tried once, then the slider shows the truth."""
    coordinator.charge_point = MagicMock()
    coordinator.data["connected"] = True
    coordinator.current_transaction_id = "tx-live"
    coordinator.data["current_limit"] = 6
    coordinator.limit_pending = True
    coordinator.async_set_current_limit = AsyncMock(return_value=False)
    coordinator.async_trigger_meter_values = AsyncMock(return_value=True)
    coordinator.async_get_composite_schedule = AsyncMock(return_value=25.0)

    await coordinator._async_update_data()
    await coordinator._async_update_data()

    coordinator.async_set_current_limit.assert_called_once_with(6)
    assert coordinator.data["current_limit"] == 25


async def test_accepted_limit_clears_pending(coordinator):
    """Any accepted limit clears the pending flag."""
    coordinator.charge_point = MagicMock()
    coordinator.limit_pending = True
    coordinator._send_charging_profile = AsyncMock(return_value=True)

    assert await coordinator.async_set_current_limit(10) is True
    assert coordinator.limit_pending is False


async def test_apply_default_limit_on_connect_when_idle(coordinator):
    """With no active session, still pre-install the limit (issue #15)."""
    coordinator.charge_point = MagicMock()
    coordinator.current_transaction_id = None
    coordinator.data["current_limit"] = 10.0
    sent = AsyncMock(return_value=True)
    coordinator._send_charging_profile = sent

    with patch("asyncio.sleep", new=AsyncMock()):
        await coordinator._apply_default_limit_on_connect()

    sent.assert_called_once()
    assert sent.call_args.args[0] == 10.0


async def test_reconnect_waits_for_a_slow_session_recovery(coordinator):
    """A session the wallbox reports late still gets no on-connect push.

    Seen live: the wallbox reported its running session after the old 5 s wait,
    and the configured maximum was pushed into it.
    """
    coordinator.charge_point = MagicMock()
    coordinator.current_transaction_id = None
    coordinator.data["current_limit"] = 28
    coordinator._send_charging_profile = AsyncMock(return_value=True)
    coordinator.async_get_composite_schedule = AsyncMock(return_value=6.0)
    waits = 0

    async def sleep(_delay):
        nonlocal waits
        waits += 1
        if waits == 25:  # about 12 s after connect
            coordinator.current_transaction_id = "tx-live"

    with patch("asyncio.sleep", new=sleep):
        await coordinator._apply_default_limit_on_connect()

    coordinator._send_charging_profile.assert_not_called()
    assert coordinator.data["current_limit"] == 6


async def test_reconnect_idle_does_not_wait_the_full_time(coordinator):
    """When the wallbox says there is no session, the limit is installed at once."""
    coordinator.charge_point = MagicMock()
    coordinator.current_transaction_id = None
    coordinator.data["current_limit"] = 10
    coordinator._no_session_to_recover = True
    coordinator._send_charging_profile = AsyncMock(return_value=True)
    sleep = AsyncMock()

    with patch("asyncio.sleep", new=sleep):
        await coordinator._apply_default_limit_on_connect()

    coordinator._send_charging_profile.assert_called_once()
    assert sleep.await_count == 1  # only the settle wait


async def test_recovery_rejected_means_no_session(coordinator):
    """A rejected recovery trigger tells the connect path the box is idle."""
    coordinator.charge_point = MagicMock()
    response = MagicMock()
    response.status = "Rejected"
    coordinator._ocpp_call = AsyncMock(return_value=response)

    with patch("asyncio.sleep", new=AsyncMock()):
        await coordinator._recover_transaction_on_connect()

    assert coordinator._no_session_to_recover is True


async def test_poll_skips_a_dead_connection(coordinator):
    """No requests are sent while the wallbox is offline."""
    coordinator.charge_point = MagicMock()
    coordinator.current_transaction_id = "tx-live"
    coordinator.data["connected"] = False
    coordinator.async_trigger_meter_values = AsyncMock(return_value=False)
    coordinator.async_get_composite_schedule = AsyncMock(return_value=None)

    await coordinator._async_update_data()

    coordinator.async_trigger_meter_values.assert_not_called()
    coordinator.async_get_composite_schedule.assert_not_called()


# ==============================================================================
# RESUME LIMIT TESTS (issue #19 - resume clears profiles without re-applying)
# ==============================================================================


async def test_resume_reinstalls_tx_default_profile(coordinator):
    """Resume must reinstall the TxDefaultProfile its clear-all wiped (issue #19).

    The Delta firmware accepts a TxProfile sent while the transaction is
    suspended but silently discards it, so without the TxDefaultProfile safety
    net the session resumed at the hardware maximum (~11kW instead of e.g. 6A).
    """
    mock_cp = MagicMock()
    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_cp.call = AsyncMock(return_value=mock_response)
    coordinator.charge_point = mock_cp
    coordinator.current_transaction_id = "tx-123"
    coordinator.data["current_limit"] = 6.0

    # Patch create_task to avoid lingering tasks from delayed_refresh
    with patch("asyncio.create_task"):
        result = await coordinator.async_resume_charging()

    assert result["success"] is True
    # Resume installs ONLY a TxDefaultProfile - never a transaction-bound
    # TxProfile that could get stuck and orphan the session (issue #25).
    purposes = _profile_purposes(mock_cp.call)
    assert purposes == [ChargingProfilePurposeEnumType.tx_default_profile]
    limits = [
        msg.charging_profile.charging_schedule[0].charging_schedule_period[0].limit
        for msg in _set_profile_messages(mock_cp.call)
    ]
    assert limits == [6.0]


@pytest.mark.parametrize("previous_state", ["SuspendedEV", "SuspendedEVSE"])
async def test_transaction_event_resume_sends_no_profile(charge_point, previous_state):
    """Suspended -> Charging must NOT send a SetChargingProfile (issue #14).

    The installed TxDefaultProfile survives the suspension. In both live
    captures of the lockout, the first rejected profile was the re-push sent
    a few ms after this transition.
    """
    charge_point.coordinator.data["charging_state"] = previous_state
    charge_point.coordinator.data["current_limit"] = 8.0
    charge_point.coordinator.async_set_current_limit = AsyncMock(return_value=True)

    await charge_point.on_transaction_event(
        event_type="Updated",
        timestamp=datetime.utcnow().isoformat(),
        trigger_reason="ChargingStateChanged",
        seq_no=2,
        transaction_info={"transaction_id": "tx-1", "charging_state": "Charging"},
    )
    await asyncio.sleep(0)

    charge_point.coordinator.async_set_current_limit.assert_not_called()
    assert charge_point.coordinator.data["charging_state"] == "Charging"


async def test_transaction_event_charging_update_does_not_reapply_limit(charge_point):
    """A routine Charging → Charging update must NOT re-push the limit."""
    charge_point.coordinator.data["charging_state"] = "Charging"
    charge_point.coordinator.async_set_current_limit = AsyncMock(return_value=True)

    await charge_point.on_transaction_event(
        event_type="Updated",
        timestamp=datetime.utcnow().isoformat(),
        trigger_reason="MeterValuePeriodic",
        seq_no=3,
        transaction_info={"transaction_id": "tx-1", "charging_state": "Charging"},
    )
    await asyncio.sleep(0)

    charge_point.coordinator.async_set_current_limit.assert_not_called()


# ==============================================================================
# OCPP CALL SERIALISATION / RESPONSE-QUEUE DESYNC TESTS (issue #14)
# ==============================================================================


class _FakeWallboxConnection:
    """Minimal websockets-like connection that drives the real ocpp pump.

    It replies to every Call (message type 2) with a CallResult
    {"status": "Accepted"} after ``response_delay`` seconds, so tests can
    exercise the library's real request/response matching (self._response_queue
    + self._get_specific_response) that issue #14 desynced.
    """

    def __init__(self, response_delay: float = 0.0):
        self.response_delay = response_delay
        self.sent: list[str] = []
        self._incoming: asyncio.Queue[str] = asyncio.Queue()

    async def send(self, message: str) -> None:
        self.sent.append(message)
        data = json.loads(message)
        if data[0] == 2:  # Call -> schedule a matching CallResult
            asyncio.create_task(self._reply(data[1]))

    async def _reply(self, unique_id: str) -> None:
        if self.response_delay:
            await asyncio.sleep(self.response_delay)
        await self._incoming.put(json.dumps([3, unique_id, {"status": "Accepted"}]))

    async def recv(self) -> str:
        return await self._incoming.get()


def _meter_trigger():
    return call.TriggerMessage(
        requested_message=MessageTriggerEnumType.meter_values,
        evse={"id": 1, "connector_id": 1},
    )


async def test_ocpp_call_raises_without_wallbox(coordinator):
    """_ocpp_call fails fast (not silently) when no wallbox is connected."""
    coordinator.charge_point = None

    with pytest.raises(RuntimeError):
        await coordinator._ocpp_call(_meter_trigger())


async def test_ocpp_call_serialises_concurrent_calls(coordinator):
    """Only one OCPP request may be in flight at a time (issue #14).

    Interleaved requests were part of what desynced the response queue; the
    coordinator lock must serialise every call regardless of how many callers
    fire concurrently.
    """
    in_flight = 0
    max_in_flight = 0

    async def fake_call(_payload):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        resp = MagicMock()
        resp.status = "Accepted"
        return resp

    cp = MagicMock()
    cp.call = fake_call
    coordinator.charge_point = cp

    await asyncio.gather(*(coordinator._ocpp_call(MagicMock()) for _ in range(8)))

    assert max_in_flight == 1


async def test_ocpp_call_uses_authoritative_timeout():
    """The wallbox response_timeout is the single authority (issue #14).

    A shorter external timeout would cancel an in-flight call() and orphan the
    reply. The backstop must therefore be longer than the library's own
    response_timeout, and the charge point must be built with it.
    """
    assert OCPP_CALL_BACKSTOP_TIMEOUT > OCPP_RESPONSE_TIMEOUT

    cp = WallboxChargePoint("CP", MagicMock(), MagicMock())
    assert cp._response_timeout == OCPP_RESPONSE_TIMEOUT


async def test_ocpp_call_stays_in_sync_through_real_pump(coordinator, caplog):
    """Rapid calls through _ocpp_call each get their own reply (issue #14).

    Runs against the real ocpp message pump: every _ocpp_call must resolve to a
    matching CallResult with no "Ignoring response with unknown unique id"
    desync, even when the wallbox is slow enough that a short external timeout
    would have cancelled the request mid-flight.
    """
    conn = _FakeWallboxConnection(response_delay=0.05)
    cp = WallboxChargePoint("CP", conn, coordinator)
    coordinator.charge_point = cp
    pump = asyncio.create_task(cp.start())

    try:
        with caplog.at_level(logging.ERROR, logger="ocpp"):
            results = await asyncio.gather(
                *(coordinator._ocpp_call(_meter_trigger()) for _ in range(10))
            )
    finally:
        pump.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pump

    assert len(results) == 10
    assert all(r.status == "Accepted" for r in results)
    assert "unknown unique id" not in caplog.text.lower()


async def test_short_external_timeout_desyncs_queue_regression(coordinator, caplog):
    """Characterises the issue #14 root cause the fix removes.

    Wrapping call() in an external timeout shorter than the wallbox's reply
    cancels the in-flight request; the late reply is then orphaned in the ocpp
    response queue and the *next* call reads it first, logging "Ignoring
    response with unknown unique id". This is exactly the log line the reporter
    saw, and precisely what _ocpp_call avoids by never using a short external
    timeout.
    """
    conn = _FakeWallboxConnection(response_delay=0.2)
    cp = WallboxChargePoint("CP", conn, coordinator)
    coordinator.charge_point = cp
    pump = asyncio.create_task(cp.start())

    try:
        with caplog.at_level(logging.ERROR, logger="ocpp"):
            # Old pattern: external timeout (0.05s) shorter than the reply (0.2s)
            # cancels the request mid-flight.
            with pytest.raises((TimeoutError, asyncio.TimeoutError)):
                await asyncio.wait_for(cp.call(_meter_trigger()), 0.05)
            # The orphaned reply now poisons the following call.
            await cp.call(_meter_trigger())

        assert "unknown unique id" in caplog.text.lower()
    finally:
        pump.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pump


# ---------------------------------------------------------------------------
# TxProfile rejection must not report success (2026-08-15)
#
# A TxDefaultProfile applies from the START of the next transaction; it does not
# touch a running session. `if ok_default or ok_tx` therefore reported success
# whenever the default landed, even though the car was still on its previous
# limit. Live consequence: 13:00:53 a 6 A limit was "applied", the car kept
# drawing 21.4 A for 14 minutes, and the grid sat at 34.6 A on a 30 A contract.
# Home Assistant believed the entity, so every load guard was blinded — the
# emergency branch requires `limit > 6` and the limit "was" 6.
# ---------------------------------------------------------------------------


def _profile_response(accepted_purposes):
    """Accept SetChargingProfile only for the listed purposes."""

    async def call(payload):
        response = MagicMock()
        response.status_info = None
        if type(payload).__name__ == "SetChargingProfile":
            purpose = payload.charging_profile.charging_profile_purpose
            response.status = "Accepted" if purpose in accepted_purposes else "Rejected"
        else:
            response.status = "Accepted"
        return response

    return call


async def test_limit_fails_when_txdefault_rejected(coordinator):
    """TxDefaultProfile rejected => failure; the entity must not claim success."""
    mock_cp = MagicMock()
    mock_cp.call = AsyncMock(
        side_effect=_profile_response(set())  # reject everything
    )
    coordinator._log_installed_profiles = AsyncMock()
    coordinator.charge_point = mock_cp
    coordinator.current_transaction_id = "tx-123"

    assert await coordinator.async_set_current_limit(6.0) is False
    # The entity must NOT claim the car is limited when it is not.
    assert coordinator.data.get("current_limit") != 6.0


async def test_limit_never_sends_tx_profile_during_session(coordinator):
    """Regression guard: a live session must never install a TxProfile.

    A transaction-bound TxProfile is what got stuck to a faulted transaction and
    orphaned mid-session control on the Delta firmware (issue #25).
    """
    mock_cp = MagicMock()
    mock_response = MagicMock()
    mock_response.status = "Accepted"
    mock_cp.call = AsyncMock(return_value=mock_response)
    coordinator.charge_point = mock_cp
    coordinator.current_transaction_id = "tx-123"

    assert await coordinator.async_set_current_limit(6.0) is True
    assert coordinator.data["current_limit"] == 6.0
    assert ChargingProfilePurposeEnumType.tx_profile not in _profile_purposes(
        mock_cp.call
    )
    # And no profile carries a transactionId.
    assert all(
        getattr(msg.charging_profile, "transaction_id", None) is None
        for msg in _set_profile_messages(mock_cp.call)
    )


async def test_limit_succeeds_with_default_only_when_no_session(coordinator):
    """With no transaction there is nothing to limit now; the default is enough."""
    mock_cp = MagicMock()
    mock_cp.call = AsyncMock(
        side_effect=_profile_response(
            {ChargingProfilePurposeEnumType.tx_default_profile}
        )
    )
    coordinator.charge_point = mock_cp
    coordinator.current_transaction_id = None
    coordinator.async_set_updated_data = MagicMock()

    assert await coordinator.async_set_current_limit(16.0) is True
    assert coordinator.data["current_limit"] == 16.0


# ==============================================================================
# ISSUE #25 - diagnostics: enforced-limit sensor, ReportChargingProfiles, faults
# ==============================================================================


async def test_report_charging_profiles_flags_stuck_txprofile(charge_point):
    """A reported transaction-bound TxProfile must raise the stuck flag."""
    await charge_point.on_report_charging_profiles(
        request_id=1,
        charging_limit_source="CSO",
        charging_profile=[
            {"id": 999, "chargingProfilePurpose": "TxProfile"},
        ],
        evse_id=1,
    )
    assert charge_point.coordinator.data["stuck_tx_profile"] is True
    assert len(charge_point.coordinator.data["installed_profiles"]) == 1


async def test_report_charging_profiles_no_stuck_for_txdefault(charge_point):
    """A TxDefaultProfile is not transaction-bound - never flags stuck."""
    await charge_point.on_report_charging_profiles(
        request_id=1,
        charging_limit_source="CSO",
        charging_profile=[
            {"id": 998, "chargingProfilePurpose": "TxDefaultProfile"},
        ],
        evse_id=1,
    )
    assert charge_point.coordinator.data["stuck_tx_profile"] is False


async def test_status_notification_faulted_sets_fault(charge_point):
    """A connector 'Faulted' surfaces as a fault state (issue #25)."""
    await charge_point.on_status_notification(
        timestamp=datetime.utcnow().isoformat(),
        connector_status="Faulted",
        evse_id=1,
        connector_id=1,
    )
    assert charge_point.coordinator.data["wallbox_fault"] is True
    assert charge_point.coordinator.data["last_fault"] == "Connector Faulted"
    assert charge_point.coordinator.data.get("last_fault_time")

    # And it clears when the connector goes back to a healthy state.
    await charge_point.on_status_notification(
        timestamp=datetime.utcnow().isoformat(),
        connector_status="Occupied",
        evse_id=1,
        connector_id=1,
    )
    assert charge_point.coordinator.data["wallbox_fault"] is False


async def test_get_composite_schedule_stores_enforced_limit(coordinator):
    """GetCompositeSchedule's first-period limit lands in enforced_limit_a."""
    mock_cp = MagicMock()
    response = MagicMock()
    response.schedule = {"charging_schedule_period": [{"limit": 10.0}]}
    mock_cp.call = AsyncMock(return_value=response)
    coordinator.charge_point = mock_cp

    assert await coordinator.async_get_composite_schedule() == 10.0
    assert coordinator.data["enforced_limit_a"] == 10.0


async def test_get_variable_reads_device_model_value(coordinator):
    """async_get_variable returns the wallbox's configured value (feature #5)."""
    mock_cp = MagicMock()
    response = MagicMock()
    response.get_variable_result = [
        {"attribute_status": "Accepted", "attribute_value": "32"}
    ]
    mock_cp.call = AsyncMock(return_value=response)
    coordinator.charge_point = mock_cp

    assert await coordinator.async_get_variable("ChargingStation", "MaxCurrent") == "32"


async def test_get_variable_returns_none_when_rejected(coordinator):
    """A rejected GetVariables read yields None, not a bogus value."""
    mock_cp = MagicMock()
    response = MagicMock()
    response.get_variable_result = [{"attribute_status": "Rejected"}]
    mock_cp.call = AsyncMock(return_value=response)
    coordinator.charge_point = mock_cp

    assert await coordinator.async_get_variable("ChargingStation", "Nope") is None


async def _run_config_read(coordinator, values):
    """Run the connect read with MaxCurrent answering ``values`` in turn."""
    coordinator.charge_point = MagicMock()
    coordinator.data["connected"] = True
    answers = iter(values)
    reads = []

    async def get_variable(component, variable):
        if variable != "MaxCurrent":
            return None
        reads.append(variable)
        return next(answers)

    coordinator.async_get_variable = get_variable
    with patch(
        "custom_components.bmw_wallbox.coordinator.asyncio.sleep", new=AsyncMock()
    ):
        await coordinator._read_config_on_connect()
    return len(reads)


async def test_max_current_read_is_retried_until_known(coordinator):
    """A failed first read does not leave the max current unknown."""
    assert await _run_config_read(coordinator, [None, "garbage", "25", "32"]) == 3
    assert coordinator.data["max_current_a"] == 25.0


async def test_max_current_read_gives_up(coordinator):
    """A wallbox that never reports it is not asked forever."""
    reads = await _run_config_read(coordinator, [None] * 20)
    assert reads == len(CONFIG_READ_DELAYS)
    assert coordinator.data.get("max_current_a") is None


async def test_max_current_retry_stops_on_new_connection(coordinator):
    """The retry of an old connection ends when the wallbox reconnects."""
    coordinator.charge_point = MagicMock()
    coordinator.data["connected"] = True
    coordinator.async_get_variable = AsyncMock(return_value=None)

    async def reconnect(_delay):
        coordinator.charge_point = MagicMock()

    with patch(
        "custom_components.bmw_wallbox.coordinator.asyncio.sleep", new=reconnect
    ):
        await coordinator._read_config_on_connect()

    coordinator.async_get_variable.assert_not_called()


async def test_first_rejection_logs_installed_profiles_once(coordinator, caplog):
    """On the first refusal in a session the installed profiles are logged once."""
    coordinator.charge_point = MagicMock()
    coordinator.current_transaction_id = "tx-1"
    rejected = MagicMock(status="Rejected", status_info=None)
    coordinator._ocpp_call = AsyncMock(return_value=rejected)
    coordinator._log_installed_profiles = AsyncMock()

    assert await coordinator.async_set_current_limit(20) is False
    assert await coordinator.async_set_current_limit(21) is False
    await asyncio.sleep(0)

    coordinator._log_installed_profiles.assert_awaited_once()


async def test_installed_profiles_are_summarised(coordinator, caplog):
    """The log shows id, purpose, stack level, transaction and limits."""
    coordinator.current_transaction_id = "tx-1"

    async def report():
        coordinator.data["installed_profiles"] = [
            {
                "id": 998,
                "stack_level": 0,
                "charging_profile_purpose": "TxDefaultProfile",
                "charging_profile_kind": "Absolute",
                "charging_schedule": [
                    {"charging_schedule_period": [{"start_period": 0, "limit": 0.0}]}
                ],
            },
            {"id": 7, "stackLevel": 1, "chargingProfilePurpose": "TxProfile"},
        ]
        return True

    coordinator.async_get_charging_profiles = report
    with (
        patch("custom_components.bmw_wallbox.coordinator.PROFILE_REPORT_WAIT", 0),
        caplog.at_level(logging.WARNING),
    ):
        await coordinator._log_installed_profiles()

    assert "'id': 998" in caplog.text
    assert "'limits': [0.0]" in caplog.text
    assert "'purpose': 'TxProfile'" in caplog.text
    assert "tx-1" in caplog.text
    assert "last EV charging needs not seen" in caplog.text


async def test_ev_charging_needs_logged_and_timed(charge_point, caplog):
    """NotifyEVChargingNeeds is logged in short form and its time kept (#14)."""
    coordinator = charge_point.coordinator
    coordinator.current_transaction_id = "tx-1"
    coordinator.data["charging_state"] = "SuspendedEV"
    with caplog.at_level(logging.INFO):
        await charge_point.on_notify_ev_charging_needs(
            evse_id=1,
            charging_needs={
                "requested_energy_transfer": "AC_three_phase",
                "departure_time": "2026-12-28T07:00:00Z",
                "ac_charging_parameters": {
                    "energy_amount": 10000,
                    "ev_min_current": 6,
                    "ev_max_current": 32,
                    "ev_max_voltage": 230,
                },
            },
        )

    assert "EV charging needs negotiated (session tx-1, state SuspendedEV)" in (
        caplog.text
    )
    assert "'energy_transfer': 'AC_three_phase'" in caplog.text
    assert "'has_departure_time': True" in caplog.text
    assert "'ac_max_current': 32" in caplog.text
    assert "2026-12-28T07:00:00Z" not in caplog.text
    assert coordinator._last_charging_needs is not None

    coordinator.async_get_charging_profiles = AsyncMock(return_value=True)
    coordinator.data["installed_profiles"] = []
    caplog.clear()
    with (
        patch("custom_components.bmw_wallbox.coordinator.PROFILE_REPORT_WAIT", 0),
        caplog.at_level(logging.WARNING),
    ):
        await coordinator._log_installed_profiles()
    assert "last EV charging needs 0 s ago" in caplog.text


def test_charging_needs_summary_camel_case():
    """Raw camelCase payloads give the same summary."""
    assert _charging_needs_summary(
        {"requestedEnergyTransfer": "DC", "dcChargingParameters": {"evMaxCurrent": 100}}
    ) == {"energy_transfer": "DC", "has_departure_time": False, "dc_max_current": 100}


_REAL_SLEEP = asyncio.sleep


def _accepting_wallbox(coordinator):
    """A wallbox that accepts every call; returns the call mock."""
    accepted = MagicMock(status="Accepted", status_info=None)
    coordinator.charge_point = MagicMock()
    coordinator.current_transaction_id = "tx-1"
    coordinator._ocpp_call = AsyncMock(return_value=accepted)
    coordinator.async_trigger_meter_values = AsyncMock(return_value=True)
    return coordinator._ocpp_call


async def test_repeated_resume_is_not_sent_again(coordinator):
    """A second start seconds after an accepted resume sends nothing."""
    calls = _accepting_wallbox(coordinator)
    with patch("asyncio.sleep", new=AsyncMock()):
        first = await coordinator.async_resume_charging(28)
        second = await coordinator.async_resume_charging(28)
        await _REAL_SLEEP(0)  # let the delayed meter refresh finish

    assert first["success"]
    assert second["success"]
    assert calls.await_count == 1


async def test_resume_is_sent_again_after_another_profile(coordinator):
    """Any other limit in between, or another limit, is sent normally."""
    calls = _accepting_wallbox(coordinator)
    with patch("asyncio.sleep", new=AsyncMock()):
        await coordinator.async_resume_charging(28)
        await coordinator.async_resume_charging(20)
        await coordinator.async_set_current_limit(16)
        await coordinator.async_resume_charging(20)
        await _REAL_SLEEP(0)

    assert calls.await_count == 4


async def test_resume_is_sent_again_after_the_window(coordinator):
    """After the window an identical resume is sent again."""
    calls = _accepting_wallbox(coordinator)
    with (
        patch("asyncio.sleep", new=AsyncMock()),
        patch("custom_components.bmw_wallbox.coordinator.time") as clock,
    ):
        clock.monotonic.side_effect = [1000.0] + [1000.0 + RESUME_REPEAT_WINDOW + 1] * 3
        first = await coordinator.async_resume_charging(28)
        second = await coordinator.async_resume_charging(28)
        await _REAL_SLEEP(0)

    assert first["success"]
    assert second["success"]

    assert calls.await_count == 2


async def test_refused_resume_does_not_start_another_session(coordinator):
    """When the wallbox refuses the resume, no RequestStartTransaction is sent
    into the running session and the start is not reported as a success."""
    coordinator.charge_point = MagicMock()
    coordinator.current_transaction_id = "tx-1"
    coordinator.data["charging_state"] = "SuspendedEV"
    coordinator.data["power"] = 0
    coordinator.async_resume_charging = AsyncMock(
        return_value={"success": False, "rejected": True, "message": "Resume rejected"}
    )
    coordinator._ocpp_call = AsyncMock()

    result = await coordinator.async_start_charging()

    assert result["success"] is False
    assert "refused" in result["message"]
    coordinator._ocpp_call.assert_not_called()

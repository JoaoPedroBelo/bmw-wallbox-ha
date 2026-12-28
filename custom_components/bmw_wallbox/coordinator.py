"""OCPP Coordinator for BMW Wallbox integration.

Author: João Belo
Independent open-source project for BMW-branded Delta Electronics wallboxes.
Not affiliated with BMW, Delta Electronics, or any other company.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
import ipaddress
import logging
import ssl
import time
from typing import Any
from urllib.parse import unquote

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from ocpp.routing import on
from ocpp.v201 import ChargePoint as cp, call, call_result
from ocpp.v201.datatypes import (
    ChargingProfileType,
    ChargingSchedulePeriodType,
    ChargingScheduleType,
    ComponentType,
    GetVariableDataType,
    IdTokenType,
    SetVariableDataType,
    VariableType,
)
from ocpp.v201.enums import (
    AttributeEnumType,
    ChargingProfileKindEnumType,
    ChargingProfilePurposeEnumType,
    ChargingRateUnitEnumType,
    IdTokenEnumType,
    NotifyEVChargingNeedsStatusEnumType,
    RegistrationStatusEnumType,
    RequestStartStopStatusEnumType,
    ResetEnumType,
    ResetStatusEnumType,
)
import websockets

from .const import (
    CONF_ALLOWED_ADDRESS,
    CONF_CHARGE_POINT_ID,
    CONF_MAX_CURRENT,
    CONF_SCAN_INTERVAL,
    DEFAULT_MAX_CURRENT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

# --- OCPP call serialisation / timeout (issue #14) ---
# The ocpp library serialises outgoing calls and matches every response to its
# request through an internal queue (see charge_point._get_specific_response).
# Cancelling a call() while it is still waiting for a response - which a short
# external asyncio.wait_for does - leaves the wallbox's late reply orphaned in
# that queue with no waiter. The next call then reads that stale reply first
# ("Ignoring response with unknown unique id"), so every response is off by one
# and SetChargingProfile appears to be ignored while the current stays stuck at
# its previous value. Under a house-load automation firing SetChargingProfile
# repeatedly (concurrently with the background meter poll) the orphans pile up
# and the desync becomes permanent.
#
# Fix: let the library's own response_timeout be the single authority on how
# long to wait (never a shorter external one that cancels mid-flight) and keep
# only a slightly longer backstop for a genuinely wedged socket.
OCPP_RESPONSE_TIMEOUT = 20.0
OCPP_CALL_BACKSTOP_TIMEOUT = 30.0

# Waits (seconds) before each attempt to read the device-model config on connect
CONFIG_READ_DELAYS = (6, 30, 60, 300, 900)

# Checks, 0.5 s apart, for the session recovered after a connect (30 s)
ON_CONNECT_RECOVERY_CHECKS = 60

# How long the current connection has to answer a ping before another address may
# replace it. Below the 10 s the websockets server allows for a handshake.
CONNECTION_PING_TIMEOUT = 8.0


def id_store(hass: HomeAssistant, entry_id: str) -> Store:
    """Storage for the id the wallbox of a config entry connects with."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}")


# A second resume to the same limit within this many seconds of an accepted one
# is not sent again: the car may still be waking up (issue #14)
RESUME_REPEAT_WINDOW = 60.0

# Seconds to wait for ReportChargingProfiles after GetChargingProfiles
PROFILE_REPORT_WAIT = 5.0


def _charging_needs_summary(needs: dict) -> dict:
    """Short form of a NotifyEVChargingNeeds chargingNeeds for the log (#14)."""

    def get(data: dict, snake: str, camel: str):
        return data.get(snake, data.get(camel)) if isinstance(data, dict) else None

    ac = get(needs, "ac_charging_parameters", "acChargingParameters") or {}
    dc = get(needs, "dc_charging_parameters", "dcChargingParameters") or {}
    summary = {
        "energy_transfer": get(
            needs, "requested_energy_transfer", "requestedEnergyTransfer"
        ),
        "has_departure_time": get(needs, "departure_time", "departureTime") is not None,
    }
    if ac:
        summary["ac_min_current"] = get(ac, "ev_min_current", "evMinCurrent")
        summary["ac_max_current"] = get(ac, "ev_max_current", "evMaxCurrent")
    if dc:
        summary["dc_max_current"] = get(dc, "ev_max_current", "evMaxCurrent")
    return summary


def _profile_summary(profile: dict) -> dict:
    """The parts of a reported charging profile that explain a rejection."""

    def get(data: dict, snake: str, camel: str) -> Any:
        return data.get(snake, data.get(camel))

    schedules = get(profile, "charging_schedule", "chargingSchedule") or [{}]
    schedule = schedules[0] if isinstance(schedules, list) else schedules
    periods = get(schedule, "charging_schedule_period", "chargingSchedulePeriod") or []
    return {
        "id": profile.get("id"),
        "purpose": get(profile, "charging_profile_purpose", "chargingProfilePurpose"),
        "stack_level": get(profile, "stack_level", "stackLevel"),
        "kind": get(profile, "charging_profile_kind", "chargingProfileKind"),
        "transaction_id": get(profile, "transaction_id", "transactionId"),
        "valid_from": get(profile, "valid_from", "validFrom"),
        "start": get(schedule, "start_schedule", "startSchedule"),
        "limits": [p.get("limit") for p in periods],
    }


def _id_from_path(path: str) -> str:
    """Charge point id in a connection path: last segment, decoded."""
    segments = [part for part in path.split("?", 1)[0].split("/") if part]
    return unquote(segments[-1]).strip().upper() if segments else ""


def _client_address(connection: Any) -> str | None:
    """IP address of the client, or None when it is not known."""
    remote = getattr(connection, "remote_address", None)
    return remote[0] if isinstance(remote, tuple) and remote else None


def _ocpp_utc_now() -> str:
    """Current UTC time as an OCPP dateTime (RFC 3339, 'Z' suffix, seconds).

    The wallbox sets its clock from BootNotification/Heartbeat ``currentTime``.
    ``datetime.utcnow().isoformat()`` has no timezone designator and carries
    microseconds; the Delta Gen 4 cannot parse it and sets its clock to the
    wrong second on every heartbeat (SecurityEventNotification
    "SettingSystemTime ... HH:MM:10Z to HH:MM:SS.ffffff"), leaving it up to
    ~60 s behind. Every SetChargingProfile then carries a startSchedule that
    is in the wallbox's future, so the new limit only takes effect when its
    clock catches up, and until then the station falls back to its install
    maximum (composite schedule [{0: 25 A}, {41: 6 A}]).
    """
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# How far in the past a charging profile's startSchedule is anchored.
# The Delta Gen 4 clock runs behind the CSMS (measured ~54 s on 2026-11-19 and
# not correctable: ClockCtrlr exposes no TimeSource/NTP variables). A profile
# anchored at the CSMS "now" is in the wallbox's future, so the new limit only
# starts when its clock catches up, and until then the station charges at its
# install maximum - every limit change briefly overshoots to e.g. 25 A, which
# defeats load management. Anchoring in the past makes the profile active the
# moment it is accepted. The margin only has to exceed the clock offset.
PROFILE_START_BACKDATE = timedelta(minutes=10)


def _profile_start_schedule() -> str:
    """startSchedule for an Absolute profile that is active immediately."""
    return (datetime.now(UTC) - PROFILE_START_BACKDATE).strftime("%Y-%m-%dT%H:%M:%SZ")


def _compute_live_current(
    data: dict[str, Any],
    reported_total: float | None,
    power: float | None,
    voltage: float | None,
    phases: int,
) -> float | None:
    """Best-effort live charging current in amps, recomputed every meter update.

    Recomputed on every MeterValues/TransactionEvent so the sensor never sticks
    at a stale value once power or phase currents change (issue #15).

    Order of preference, by observed reliability on the BMW/Delta firmware:
    1. the average of the active per-phase currents (these update correctly),
    2. a value derived from power and voltage (always fresh while charging),
    3. a directly reported non-phased Current.Import - LAST resort, because this
       firmware leaves that total register frozen at the pre-limit value while
       the per-phase readings track reality.
    Returns None when nothing usable is available.
    """
    active = [
        x
        for x in (
            data.get("current_l1") or 0,
            data.get("current_l2") or 0,
            data.get("current_l3") or 0,
        )
        if x > 0
    ]
    if active:
        return round(sum(active) / len(active), 1)

    if power and power > 0 and voltage and voltage > 0:
        if phases == 3:
            return round(power / (voltage * 1.732), 1)  # sqrt(3) ≈ 1.732
        return round(power / voltage, 1)

    if reported_total is not None:
        return round(reported_total, 1)

    return None


class WallboxChargePoint(cp):
    """ChargePoint handler for the BMW wallbox."""

    def __init__(
        self,
        charge_point_id: str,
        websocket,
        coordinator: BMWWallboxCoordinator,
        response_timeout: float = OCPP_RESPONSE_TIMEOUT,
    ):
        """Initialize the ChargePoint.

        ``response_timeout`` is the single authority on how long we wait for a
        wallbox reply; command paths must not wrap ``call()`` in a shorter
        timeout (issue #14 - see OCPP_RESPONSE_TIMEOUT).
        """
        super().__init__(charge_point_id, websocket, response_timeout=response_timeout)
        self.coordinator = coordinator
        self.current_transaction_id: str | None = None
        _LOGGER.info("Initialized ChargePoint: %s", charge_point_id)

    @on("BootNotification")
    async def on_boot_notification(self, charging_station, reason, **kwargs):
        """Handle BootNotification from wallbox."""
        _LOGGER.info("Boot Notification received from %s", self.id)
        _LOGGER.debug("Charging Station: %s", charging_station)

        # Store device info
        self.coordinator.device_info = {
            "model": charging_station.get("model", "Unknown"),
            "vendor": charging_station.get("vendor_name", "BMW"),
            "serial_number": charging_station.get("serial_number", "Unknown"),
            "firmware_version": charging_station.get("firmware_version", "Unknown"),
        }

        return call_result.BootNotification(
            current_time=_ocpp_utc_now(),
            interval=10,
            status=RegistrationStatusEnumType.accepted,
        )

    @on("StatusNotification")
    async def on_status_notification(
        self, timestamp, connector_status, evse_id, connector_id, **kwargs
    ):
        """Handle StatusNotification."""
        _LOGGER.info(
            "📡 StatusNotification: EVSE=%s, Connector=%s, Status=%s",
            evse_id,
            connector_id,
            connector_status,
        )

        # Update coordinator data
        self.coordinator.data["connector_status"] = connector_status
        self.coordinator.data["evse_id"] = evse_id
        self.coordinator.data["connector_id"] = connector_id

        # Surface a connector fault as a first-class state. A mid-session
        # "Faulted" is exactly what silently orphaned the transaction on the
        # Delta firmware (issue #25); it must be visible in HA, not buried in a
        # log line. Entities only - the integration never sends notifications.
        if connector_status == "Faulted":
            self.coordinator.data["wallbox_fault"] = True
            self.coordinator.data["last_fault"] = "Connector Faulted"
            self.coordinator.data["last_fault_time"] = datetime.utcnow().isoformat()
            _LOGGER.warning("⚠️ Connector FAULTED (EVSE=%s)", evse_id)
        elif connector_status in ("Available", "Occupied"):
            self.coordinator.data["wallbox_fault"] = False

        self.coordinator.async_set_updated_data(self.coordinator.data)

        return call_result.StatusNotification()

    @on("MeterValues")
    async def on_meter_values(self, evse_id, meter_value, **kwargs):
        """Handle MeterValues from wallbox (triggered or periodic)."""
        _LOGGER.info("📊 MeterValues received for EVSE %s", evse_id)

        reported_total_current = None  # non-phased Current.Import seen this event
        for mv in meter_value:
            timestamp = mv.get("timestamp")
            _LOGGER.debug("  Timestamp: %s", timestamp)

            for sample in mv.get("sampled_value", []):
                measurand = sample.get("measurand", "Energy.Active.Import.Register")
                value = sample.get("value")
                phase = sample.get("phase")
                context = sample.get("context")

                _LOGGER.info(
                    "  📈 %s = %s (phase=%s, context=%s)",
                    measurand,
                    value,
                    phase,
                    context,
                )

                # Update coordinator data
                if measurand == "Power.Active.Import":
                    self.coordinator.data["power"] = float(value)
                elif measurand == "Energy.Active.Import.Register":
                    # Only update energy_total if new value is positive and >= current
                    # This prevents utility meters from being corrupted by 0/reset values
                    new_energy = float(value) / 1000.0
                    current_energy = self.coordinator.data.get("energy_total")
                    if new_energy > 0 and (
                        current_energy is None or new_energy >= current_energy
                    ):
                        self.coordinator.data["energy_total"] = new_energy
                    else:
                        _LOGGER.debug(
                            "Ignoring energy_total update: new=%.3f kWh, current=%s kWh "
                            "(value must be > 0 and >= current)",
                            new_energy,
                            current_energy,
                        )
                elif measurand == "Current.Import":
                    if phase in ("L1", "L1-N"):
                        self.coordinator.data["current_l1"] = float(value)
                    elif phase in ("L2", "L2-N"):
                        self.coordinator.data["current_l2"] = float(value)
                    elif phase in ("L3", "L3-N"):
                        self.coordinator.data["current_l3"] = float(value)
                    else:
                        reported_total_current = float(value)
                elif measurand == "Voltage":
                    if phase == "L1-N":
                        self.coordinator.data["voltage_l1"] = float(value)
                    elif phase == "L2-N":
                        self.coordinator.data["voltage_l2"] = float(value)
                    elif phase == "L3-N":
                        self.coordinator.data["voltage_l3"] = float(value)
                    else:
                        self.coordinator.data["voltage"] = float(value)

        # Recompute the live current so the sensor never sticks (issue #15)
        self.coordinator.data["current"] = _compute_live_current(
            self.coordinator.data,
            reported_total_current,
            self.coordinator.data.get("power") or 0,
            self.coordinator.data.get("voltage") or 0,
            self.coordinator.data.get("phases_used", 1) or 1,
        )

        self.coordinator.async_set_updated_data(self.coordinator.data)
        return call_result.MeterValues()

    @on("Heartbeat")
    async def on_heartbeat(self, **kwargs):
        """Handle Heartbeat from wallbox."""
        _LOGGER.debug("Heartbeat from %s", self.id)

        # Update connection status
        self.coordinator.data["connected"] = True
        self.coordinator.data["last_heartbeat"] = datetime.utcnow()

        return call_result.Heartbeat(current_time=_ocpp_utc_now())

    @on("TransactionEvent")
    async def on_transaction_event(
        self,
        event_type,
        timestamp,
        trigger_reason,
        seq_no,
        transaction_info,
        **kwargs,
    ):
        """Handle TransactionEvent - contains all the sensor data!"""
        _LOGGER.info(
            "📊 TransactionEvent: type=%s, reason=%s, seq=%s, state=%s",
            event_type,
            trigger_reason,
            seq_no,
            transaction_info.get("charging_state", "Unknown"),
        )

        # Extract transaction ID
        self.current_transaction_id = transaction_info.get("transaction_id")
        self.coordinator.current_transaction_id = self.current_transaction_id

        # On a fresh session start, push the configured limit immediately so the
        # wallbox doesn't run at full power until the next poll (issue #15).
        if event_type == "Started":
            asyncio.create_task(
                self.coordinator.async_apply_limit_on_transaction_start()
            )

        # No SetChargingProfile when charging resumes from a suspended state.
        # The old re-push existed for TxProfiles the firmware discarded while
        # suspended (issue #19); since v2.0.0 only a TxDefaultProfile is used,
        # and it survives the suspension. In both live captures of the
        # "rejects every profile until reboot" lockout (#14), the first
        # rejected SetChargingProfile was exactly this re-push, sent within a
        # few ms of the SuspendedEV/SuspendedEVSE -> Charging transition.

        # Update coordinator data with basic transaction info
        self.coordinator.data.update(
            {
                "transaction_id": self.current_transaction_id,
                "charging_state": transaction_info.get("charging_state", "Unknown"),
                "event_type": event_type,
                "trigger_reason": trigger_reason,
                "sequence_number": seq_no,
                "last_update": timestamp,
                "stopped_reason": transaction_info.get("stopped_reason"),
            }
        )

        # Extract ID token info
        id_token = kwargs.get("id_token", {})
        if id_token:
            self.coordinator.data["id_token"] = id_token.get("id_token")
            self.coordinator.data["id_token_type"] = id_token.get("type")

        # Extract meter values if present
        reported_total_current = None  # non-phased Current.Import seen this event
        meter_value = kwargs.get("meter_value", [])
        if meter_value:
            _LOGGER.info("📊 Processing %d meter value(s)", len(meter_value))
            measurands_found = []
            for mv in meter_value:
                for sample in mv.get("sampled_value", []):
                    measurand = sample.get("measurand")
                    value = sample.get("value")
                    phase = sample.get("phase")
                    context = sample.get("context")
                    location = sample.get("location")

                    measurands_found.append(
                        f"{measurand}={value}" + (f"[{phase}]" if phase else "")
                    )
                    _LOGGER.info(
                        "  📈 %s = %s (phase=%s, context=%s, location=%s)",
                        measurand,
                        value,
                        phase,
                        context,
                        location,
                    )

                    # Store context and location for all measurands
                    if context:
                        self.coordinator.data["context"] = context
                    if location:
                        self.coordinator.data["location"] = location

                    # Power measurements
                    if measurand == "Power.Active.Import":
                        self.coordinator.data["power"] = float(value)
                    elif measurand == "Power.Active.Export":
                        self.coordinator.data["power_active_export"] = float(value)
                    elif measurand == "Power.Reactive.Import":
                        self.coordinator.data["power_reactive_import"] = float(value)
                    elif measurand == "Power.Reactive.Export":
                        self.coordinator.data["power_reactive_export"] = float(value)
                    elif measurand == "Power.Offered":
                        self.coordinator.data["power_offered"] = float(value)
                    elif measurand == "Power.Factor":
                        self.coordinator.data["power_factor"] = float(value)

                    # Energy measurements
                    elif measurand == "Energy.Active.Import.Register":
                        # Only update energy_total if new value is positive and >= current
                        # This prevents utility meters from being corrupted by 0/reset values
                        new_energy = float(value) / 1000.0
                        current_energy = self.coordinator.data.get("energy_total")
                        if new_energy > 0 and (
                            current_energy is None or new_energy >= current_energy
                        ):
                            self.coordinator.data["energy_total"] = new_energy
                        else:
                            _LOGGER.debug(
                                "Ignoring energy_total update: new=%.3f kWh, "
                                "current=%s kWh (value must be > 0 and >= current)",
                                new_energy,
                                current_energy,
                            )
                    elif measurand == "Energy.Active.Export.Register":
                        self.coordinator.data["energy_active_export"] = (
                            float(value) / 1000
                        )
                    elif measurand == "Energy.Reactive.Import.Register":
                        self.coordinator.data["energy_reactive_import"] = (
                            float(value) / 1000
                        )
                    elif measurand == "Energy.Reactive.Export.Register":
                        self.coordinator.data["energy_reactive_export"] = (
                            float(value) / 1000
                        )

                    # Current measurements (per phase)
                    elif measurand == "Current.Import":
                        current_value = float(value)
                        if phase == "L1":
                            self.coordinator.data["current_l1"] = current_value
                        elif phase == "L2":
                            self.coordinator.data["current_l2"] = current_value
                        elif phase == "L3":
                            self.coordinator.data["current_l3"] = current_value
                        else:
                            # Total or unspecified - prefer this as the live current
                            reported_total_current = current_value

                        _LOGGER.debug("Current: value=%s, phase=%s", value, phase)

                    # Voltage measurements (per phase)
                    elif measurand == "Voltage":
                        if phase == "L1" or phase == "L1-N":
                            self.coordinator.data["voltage_l1"] = float(value)
                        elif phase == "L2" or phase == "L2-N":
                            self.coordinator.data["voltage_l2"] = float(value)
                        elif phase == "L3" or phase == "L3-N":
                            self.coordinator.data["voltage_l3"] = float(value)
                        else:
                            # Average or unspecified
                            self.coordinator.data["voltage"] = float(value)

                    # Other measurements
                    elif measurand == "Frequency":
                        self.coordinator.data["frequency"] = float(value)
                    elif measurand == "Temperature":
                        self.coordinator.data["temperature"] = float(value)

            # Log all measurands found for debugging
            if measurands_found:
                _LOGGER.info("📊 All measurands: %s", ", ".join(measurands_found))
        else:
            _LOGGER.debug("No meter_value in TransactionEvent")

        # Extract other fields
        if "number_of_phases_used" in kwargs:
            self.coordinator.data["phases_used"] = kwargs["number_of_phases_used"]

        # === POST-PROCESSING: Calculate missing values ===

        power = self.coordinator.data.get("power", 0) or 0
        voltage = self.coordinator.data.get("voltage", 0) or 0
        phases = self.coordinator.data.get("phases_used", 1) or 1

        # If voltage not reported but we have power, use typical EU grid voltage
        if (voltage == 0 or voltage is None) and power > 0:
            # Use typical EU single-phase voltage (230V)
            voltage = 230.0
            self.coordinator.data["voltage"] = voltage
            _LOGGER.debug("Using typical grid voltage: 230V (not reported by wallbox)")

        # Calculate voltage from per-phase if main voltage is missing
        if voltage == 0 or voltage is None:
            l1 = self.coordinator.data.get("voltage_l1", 0) or 0
            l2 = self.coordinator.data.get("voltage_l2", 0) or 0
            l3 = self.coordinator.data.get("voltage_l3", 0) or 0
            if l1 or l2 or l3:
                active = [x for x in [l1, l2, l3] if x > 0]
                if active:
                    voltage = sum(active) / len(active)
                    self.coordinator.data["voltage"] = voltage
                    _LOGGER.debug("Calculated voltage from phases: %.0fV", voltage)

        # === Live charging current (issue #15) ===
        # Recompute on every event so the sensor never sticks at a stale value
        # once power/phase currents change. Priority: directly reported total →
        # per-phase average → derived from power/voltage.
        self.coordinator.data["current"] = _compute_live_current(
            self.coordinator.data, reported_total_current, power, voltage, phases
        )

        # Smart connector status - derive from charging state if not explicitly set
        if self.coordinator.data.get("connector_status") == "Unknown":
            charging_state = self.coordinator.data.get("charging_state")
            if charging_state in [
                "Charging",
                "SuspendedEV",
                "SuspendedEVSE",
                "EVConnected",
            ]:
                self.coordinator.data["connector_status"] = "Occupied"
            elif charging_state == "Available":
                self.coordinator.data["connector_status"] = "Available"
            elif charging_state == "Faulted":
                self.coordinator.data["connector_status"] = "Faulted"

        # Session ended — clear live readings so the sensors don't stay frozen at
        # the last value once charging stops (issue #15).
        if event_type == "Ended":
            for key in ("current", "power", "current_l1", "current_l2", "current_l3"):
                self.coordinator.data[key] = 0
            # A session that ended paused leaves the 0 A TxDefaultProfile
            # installed, which would start the next session at 0 A (issue #36).
            if self.coordinator._pause_profile_installed:
                asyncio.create_task(
                    self.coordinator.async_restore_limit_after_paused_session()
                )

        # Trigger update
        self.coordinator.async_set_updated_data(self.coordinator.data)

        return call_result.TransactionEvent()

    @on("NotifyReport")
    async def on_notify_report(
        self, request_id, seq_no, generated_at, report_data, **kwargs
    ):
        """Handle NotifyReport - configuration data."""
        _LOGGER.debug("Notify Report: request_id=%s, seq=%s", request_id, seq_no)
        return call_result.NotifyReport()

    @on("SecurityEventNotification")
    async def on_security_event_notification(self, type, timestamp, **kwargs):
        """Handle SecurityEventNotification - wallbox security events like time sync."""
        _LOGGER.debug("Security Event: type=%s, timestamp=%s", type, timestamp)
        return call_result.SecurityEventNotification()

    @on("NotifyEvent")
    async def on_notify_event(self, **kwargs):
        """Handle NotifyEvent (OCPP 2.0.1).

        Some chargers send this frequently. We accept it to avoid repeated
        NotImplementedError / KeyError that can overload HA logs and event loop.
        We also surface Alert/Fault events as a fault state so they are visible
        in HA (entities only, no notifications - issue #25).
        """
        _LOGGER.debug("NotifyEvent received: %s", kwargs)
        for event in kwargs.get("event_data", []) or []:
            trigger = str(event.get("trigger", ""))
            if trigger not in ("Alerting", "Delta"):
                continue
            comp = (event.get("component") or {}).get("name", "?")
            var = (event.get("variable") or {}).get("name", "?")
            reason = f"{comp}.{var}={event.get('actual_value', '')}"
            tech = event.get("tech_info")
            if tech:
                reason += f" ({tech})"
            self.coordinator.data["last_fault"] = reason
            self.coordinator.data["last_fault_time"] = datetime.utcnow().isoformat()
            _LOGGER.warning("⚠️ Wallbox NotifyEvent alert: %s", reason)
            self.coordinator.async_set_updated_data(self.coordinator.data)
        return call_result.NotifyEvent()

    @on("NotifyEVChargingNeeds")
    async def on_notify_ev_charging_needs(self, **kwargs):
        """Handle NotifyEVChargingNeeds (OCPP 2.0.1 / ISO 15118).

        BMW Wallbox Plus Gen 4 (Delta) firmware sends this during the EV
        charging negotiation. Without a registered handler the ocpp library
        replies with a CallError (NotImplementedError) and floods the HA log.
        Acknowledging it cleanly (Accepted) stops the error spam and keeps the
        OCPP session healthy. Same approach as NotifyEvent. See issue #14.
        """
        _LOGGER.debug("NotifyEVChargingNeeds received: %s", kwargs)
        coordinator = self.coordinator
        coordinator._last_charging_needs = time.monotonic()
        _LOGGER.info(
            "EV charging needs negotiated (session %s, state %s): %s",
            coordinator.current_transaction_id,
            coordinator.data.get("charging_state"),
            _charging_needs_summary(
                kwargs.get("charging_needs", kwargs.get("chargingNeeds")) or {}
            ),
        )
        return call_result.NotifyEVChargingNeeds(
            status=NotifyEVChargingNeedsStatusEnumType.accepted
        )

    @on("NotifyChargingLimit")
    async def on_notify_charging_limit(self, **kwargs):
        """Handle NotifyChargingLimit (OCPP 2.0.1).

        The BMW/Delta Gen 4 firmware sends this (even with no car charging, e.g.
        chargingLimitSource 'SO') to report an externally imposed charging limit.
        Without a handler the ocpp library replies with a CallError
        (NotImplementedError) and floods the HA log. We just acknowledge it. See
        issue #14, same approach as NotifyEVChargingNeeds / NotifyEvent.
        """
        _LOGGER.debug("NotifyChargingLimit received: %s", kwargs)
        return call_result.NotifyChargingLimit()

    @on("ClearedChargingLimit")
    async def on_cleared_charging_limit(self, **kwargs):
        """Handle ClearedChargingLimit (OCPP 2.0.1).

        The counterpart of NotifyChargingLimit - sent when an external charging
        limit is lifted. Acknowledged for the same reason (issue #14).
        """
        _LOGGER.debug("ClearedChargingLimit received: %s", kwargs)
        return call_result.ClearedChargingLimit()

    @on("ReportChargingProfiles")
    async def on_report_charging_profiles(
        self, request_id, charging_limit_source, charging_profile, evse_id, **kwargs
    ):
        """Handle ReportChargingProfiles - the reply to GetChargingProfiles.

        Without a handler the ocpp library answers with a CallError
        (NotImplementedError) and the query is lost. We store the reported
        profiles so a diagnostic can see exactly what the wallbox has installed,
        and warn if a transaction-bound ``TxProfile`` is present: the integration
        never installs one anymore (issue #25), so a lingering TxProfile means a
        profile is stuck to the transaction and mid-session limit changes will be
        silently rejected until the wallbox is rebooted.
        """
        profiles = charging_profile or []
        # tbc (to-be-continued) => more pages follow; accumulate, else replace.
        if kwargs.get("tbc"):
            self.coordinator.data.setdefault("installed_profiles", []).extend(profiles)
        else:
            existing = self.coordinator.data.get("installed_profiles", [])
            self.coordinator.data["installed_profiles"] = existing + profiles

        all_profiles = self.coordinator.data.get("installed_profiles", [])
        stuck = [
            p
            for p in all_profiles
            if p.get("charging_profile_purpose") == "TxProfile"
            or p.get("chargingProfilePurpose") == "TxProfile"
        ]
        self.coordinator.data["stuck_tx_profile"] = bool(stuck)
        if stuck:
            _LOGGER.warning(
                "⚠️ Wallbox has a stuck transaction-bound TxProfile installed "
                "(%s); mid-session limit changes may be rejected until reboot: %s",
                len(stuck),
                stuck,
            )
        self.coordinator.async_set_updated_data(self.coordinator.data)
        return call_result.ReportChargingProfiles()


class BMWWallboxCoordinator(DataUpdateCoordinator):
    """Class to manage fetching BMW Wallbox data."""

    def __init__(
        self,
        hass: HomeAssistant,
        config: dict[str, Any],
        entry_id: str | None = None,
    ) -> None:
        """Initialize."""
        scan_interval = config.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )

        self.config = config
        self.server = None
        self.charge_point: WallboxChargePoint | None = None
        # Which client is the wallbox (see _refusal_reason)
        self._configured_id = _id_from_path(config.get(CONF_CHARGE_POINT_ID, ""))
        self._known_id: str | None = None
        self._id_store = id_store(hass, entry_id) if entry_id else None
        allowed = config.get(CONF_ALLOWED_ADDRESS)
        self._allowed_network = (
            ipaddress.ip_network(allowed, strict=False) if allowed else None
        )
        self._connection: Any = None
        self._connection_id: str | None = None
        self._connection_address: str | None = None
        self._connect_lock = asyncio.Lock()
        self._refused: set[tuple[str, str | None, str]] = set()
        # (transaction, limit, monotonic time) of the last accepted resume, cleared
        # by any other charging profile
        self._last_resume: tuple[str | None, float, float] | None = None
        # Session whose installed profiles were already logged after a rejection
        self._profiles_logged_for: str | None = None
        # monotonic time of the last NotifyEVChargingNeeds (issue #14)
        self._last_charging_needs: float | None = None
        # Set when the wallbox says there is no session to recover after a connect
        self._no_session_to_recover = False
        self.current_transaction_id: str | None = None
        self.device_info: dict[str, Any] = {}
        # Serialises every outbound OCPP call (see _ocpp_call, issue #14).
        self._call_lock = asyncio.Lock()
        # Serialises whole limit-change sequences (see async_set_current_limit).
        self._limit_lock = asyncio.Lock()
        # True while the 0 A pause is the installed TxDefaultProfile (issue #36).
        # A TxDefaultProfile also applies to every future transaction, so a
        # session that ends paused must not leave 0 A for the next plug-in.
        self._pause_profile_installed = False
        # True when a limit was requested while no transaction was known (e.g.
        # during the seconds after an OCPP reconnect, before the running session
        # is recovered). The poll sends it once the session is known, so the
        # request is not silently dropped while the wallbox keeps the old limit.
        self.limit_pending = False

        # Initialize data
        self.data: dict[str, Any] = {
            "connected": False,
            "charging_state": "Unknown",
            "power": 0.0,
            "energy_total": None,  # None until first valid reading (prevents 0 corruption)
            "current": 0.0,
            "voltage": 0.0,
            "transaction_id": None,
            "connector_status": "Unknown",
            "evse_id": 1,
            "connector_id": 1,
            "phases_used": 1,
            "last_heartbeat": None,
            "event_type": None,
            "trigger_reason": None,
            "stopped_reason": None,
            "sequence_number": 0,
            "last_update": None,
            "id_token": None,
            "id_token_type": None,
            "context": None,
            "location": None,
            # Additional power measurements
            "power_active_export": None,
            "power_reactive_import": None,
            "power_reactive_export": None,
            "power_offered": None,
            "power_factor": None,
            # Additional energy measurements
            "energy_active_export": None,
            "energy_reactive_import": None,
            "energy_reactive_export": None,
            # Per-phase measurements
            "current_l1": None,
            "current_l2": None,
            "current_l3": None,
            "voltage_l1": None,
            "voltage_l2": None,
            "voltage_l3": None,
            # Other measurements
            "frequency": None,
            "temperature": None,
            # Configurable settings
            "led_brightness": 46,  # Default from capabilities report
            "current_limit": config.get(CONF_MAX_CURRENT, DEFAULT_MAX_CURRENT),
        }

    async def _ocpp_call(self, payload: Any) -> Any:
        """Send one OCPP request, serialised and with a single authoritative timeout.

        Every wallbox command and background poll funnels through here so that:

        * only one request is ever in flight - this keeps multi-step sequences
          (e.g. ClearChargingProfile then SetChargingProfile) from interleaving
          with the periodic meter poll, and
        * ``call()`` is never wrapped in a timeout shorter than the library's own
          ``response_timeout``. A shorter external timeout used to cancel the
          request mid-flight; the wallbox's late reply was then orphaned in the
          ocpp response queue, desyncing every following response so
          SetChargingProfile appeared ignored and the current stuck at its
          previous value (issue #14).

        Raises ``TimeoutError`` if the wallbox never answers (backstop), or
        ``RuntimeError`` if no wallbox is connected.
        """
        if not self.charge_point:
            raise RuntimeError("Wallbox not connected")
        async with self._call_lock:
            return await asyncio.wait_for(
                self.charge_point.call(payload), OCPP_CALL_BACKSTOP_TIMEOUT
            )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from the wallbox."""
        # When there's an active transaction, proactively request fresh meter values.
        # Some wallboxes don't include meter_value in TransactionEvent messages,
        # so we can't rely purely on push-based updates.
        if (
            self.charge_point
            and self.current_transaction_id
            and self.data.get("connected")
        ):
            if self.limit_pending and self.data.get("current_limit"):
                # One attempt only: a rejected profile is not retried every poll.
                self.limit_pending = False
                _LOGGER.info(
                    "Sending %sA requested before the session was recovered",
                    self.data["current_limit"],
                )
                if not await self.async_set_current_limit(self.data["current_limit"]):
                    await self._adopt_enforced_limit()
            await self.async_trigger_meter_values()
            # Read the limit the wallbox is actually enforcing (issue #25) so
            # sensor.enforced_current_limit reflects the truth, not the request.
            await self.async_get_composite_schedule()
        return self.data

    async def async_configure_wallbox_for_pause_resume(self) -> None:
        """Configure wallbox to allow pause/resume without ending transaction.

        Sets StopTxOnEVSideDisconnect to false so we can use SetChargingProfile(0A)
        to pause without the transaction ending.
        """
        if not self.charge_point:
            return

        _LOGGER.info("🔧 Configuring wallbox for pause/resume support...")

        try:
            # Try to set StopTxOnEVSideDisconnect to false
            set_var = SetVariableDataType(
                attribute_type=AttributeEnumType.actual,
                attribute_value="false",
                component=ComponentType(name="TxCtrlr"),
                variable=VariableType(name="StopTxOnEVSideDisconnect"),
            )

            response = await self._ocpp_call(
                call.SetVariables(set_variable_data=[set_var])
            )

            if response.set_variable_result:
                result = response.set_variable_result[0]
                status = result.get("attribute_status", "Unknown")
                _LOGGER.info("StopTxOnEVSideDisconnect configuration: %s", status)
                if status == "Accepted":
                    _LOGGER.info("✅ Wallbox configured for pause/resume!")
                else:
                    # Delta Gen 4 firmware rejects this variable, yet pause still
                    # works via a 0A SetChargingProfile - so this is informational,
                    # not a real failure (issue #14).
                    _LOGGER.info(
                        "StopTxOnEVSideDisconnect not settable (%s); pause/resume "
                        "still works via a 0A charging profile",
                        status,
                    )
        except Exception as e:
            _LOGGER.warning("Could not configure StopTxOnEVSideDisconnect: %s", e)

    async def async_start_server(self) -> None:
        """Start the OCPP WebSocket server."""
        # Never log the RFID token, not even in part: users post these logs
        _LOGGER.info(
            "Starting OCPP server on port %s (RFID token: %s)",
            self.config["port"],
            "configured" if self.config.get("rfid_token") else "not configured",
        )

        # Setup SSL context - load_cert_chain is blocking, run in executor
        ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        await self.hass.async_add_executor_job(
            ssl_context.load_cert_chain,
            self.config["ssl_cert"],
            self.config["ssl_key"],
        )

        await self._load_known_id()

        # Start server
        self.server = await websockets.serve(
            self._on_connect,
            "0.0.0.0",
            self.config["port"],
            subprotocols=["ocpp2.0.1"],
            ssl=ssl_context,
            process_request=self._process_request,
        )

        _LOGGER.info("OCPP server started successfully")

    async def _load_known_id(self) -> None:
        """Load the id the wallbox connected with before."""
        if self._id_store and (stored := await self._id_store.async_load()):
            self._known_id = stored.get("charge_point_id")

    async def _save_known_id(self) -> None:
        """Keep the accepted id across restarts: other ids are refused.

        The configured id was never compared before 2.1.0, so an installation
        may work with an id that is written differently. The first wallbox is
        therefore accepted and remembered; the configured id always wins over it.
        """
        if self._known_id != self._configured_id:
            _LOGGER.warning(
                "The wallbox connected with the id %.64r, which is not the configured "
                "Charge Point ID. It is accepted and remembered; other ids are refused",
                self._known_id,
            )
        if self._id_store:
            try:
                await self._id_store.async_save({"charge_point_id": self._known_id})
            except Exception as err:
                _LOGGER.warning("Could not save the wallbox id: %s", err)

    async def _current_connection_alive(self) -> bool:
        """Ping the current connection."""
        if self._connection is None:
            return False
        try:
            async with asyncio.timeout(CONNECTION_PING_TIMEOUT):
                await (await self._connection.ping())
        except Exception:
            return False
        return True

    async def _refusal_reason(
        self, charge_point_id: str, address: str | None
    ) -> str | None:
        """Why this client may not be the wallbox, or None to accept it."""
        allowed = self._allowed_network
        if allowed and (
            address is None or ipaddress.ip_address(address) not in allowed
        ):
            return "its address is not the allowed one"

        is_configured = charge_point_id == self._configured_id
        if not is_configured and self._known_id not in (None, charge_point_id):
            return "its id is not the Charge Point ID of this wallbox"

        # A reconnect comes from the same address and is accepted at once, even
        # while the old connection still looks open.
        if self._connection is None or address == self._connection_address:
            return None
        if is_configured and self._connection_id != self._configured_id:
            return None
        if await self._current_connection_alive():
            return "the wallbox is already connected from another address"
        return None

    def _log_refused(
        self, charge_point_id: str, address: str | None, reason: str
    ) -> None:
        """Warn once per client and reason, then only at debug level."""
        key = (charge_point_id, address, reason)
        first = key not in self._refused and len(self._refused) < 50
        if first:
            self._refused.add(key)
        _LOGGER.log(
            logging.WARNING if first else logging.DEBUG,
            "Refused a connection from %s with the id %.64r: %s",
            address,
            charge_point_id,
            reason,
        )

    async def _process_request(self, connection: Any, request: Any) -> Any:
        """Refuse a client in the HTTP handshake, before any OCPP object exists."""
        if isinstance(connection, str):
            # Old websockets API (path, headers): no address here, _on_connect checks
            return None
        charge_point_id = _id_from_path(request.path)
        address = _client_address(connection)
        reason = await self._refusal_reason(charge_point_id, address)
        if reason is None:
            return None
        self._log_refused(charge_point_id, address, reason)
        return connection.respond(HTTPStatus.FORBIDDEN, "Not accepted\n")

    async def _on_connect(self, websocket: Any) -> None:
        """Handle a new wallbox connection."""
        # Get path from websocket for newer websockets library
        path = (
            websocket.request.path if hasattr(websocket, "request") else websocket.path
        )
        charge_point_id = _id_from_path(path)
        address = _client_address(websocket)

        # Checked again: two clients can pass the handshake at the same time
        async with self._connect_lock:
            reason = await self._refusal_reason(charge_point_id, address)
            if reason is None:
                replaced = self._connection
                self._connection = websocket
                self._connection_id = charge_point_id
                self._connection_address = address
                new_id = self._known_id != charge_point_id
                self._known_id = charge_point_id
                charge_point = WallboxChargePoint(charge_point_id, websocket, self)
                self.charge_point = charge_point
        if reason is not None:
            self._log_refused(charge_point_id, address, reason)
            await websocket.close(1008, "Not accepted")
            return

        _LOGGER.info("Wallbox connected: %s", charge_point_id)
        self._no_session_to_recover = False
        self.data["connected"] = True
        self.async_set_updated_data(self.data)

        # Request meter values on connect to get current energy
        asyncio.create_task(self._request_meter_values_on_connect())

        # Configure wallbox for pause/resume support
        asyncio.create_task(self.async_configure_wallbox_for_pause_resume())

        # Recover transaction state (id_token, transaction_id) after HA restart
        asyncio.create_task(self._recover_transaction_on_connect())

        # Install TxDefaultProfile so the first session starts at the limit
        asyncio.create_task(self._apply_default_limit_on_connect())

        # Read installed profiles for the stuck-TxProfile diagnostic (issue #25)
        asyncio.create_task(self._get_profiles_on_connect())

        # Read device-model config (hardware max current, LED brightness)
        asyncio.create_task(self._read_config_on_connect())

        if new_id:
            asyncio.create_task(self._save_known_id())
        if replaced is not None:
            asyncio.create_task(replaced.close())

        try:
            await charge_point.start()
        except websockets.exceptions.ConnectionClosed:
            _LOGGER.warning("Wallbox disconnected: %s", charge_point_id)
        finally:
            # A late close of a replaced connection must not touch the new one
            if self._connection is websocket:
                self._connection = None
                self.data["connected"] = False
                self.async_set_updated_data(self.data)

    async def _request_meter_values_on_connect(self) -> None:
        """Request meter values after wallbox connects."""
        # Wait for connection to stabilize
        await asyncio.sleep(3)
        if self.charge_point:
            _LOGGER.info("Requesting meter values on connect...")
            await self.async_trigger_meter_values()

    async def _get_profiles_on_connect(self) -> None:
        """Read installed charging profiles a few seconds after connect."""
        await asyncio.sleep(5)
        if self.charge_point:
            await self.async_get_charging_profiles()

    async def _read_config_on_connect(self) -> None:
        """Read slow-changing device-model config after connect.

        The hardware max current (the real ceiling for load management) and the
        LED brightness (issue #25 / feature #5). GetVariables is a plain read.
        Retried a few times until the max current is known: after a single failed
        read it stayed unknown until the next reconnect.
        """
        charge_point = self.charge_point
        for delay in CONFIG_READ_DELAYS:
            await asyncio.sleep(delay)
            # Gone, or replaced by a newer connection that does its own reads
            if (
                not charge_point
                or self.charge_point is not charge_point
                or not self.data.get("connected")
            ):
                return
            max_read = False
            max_a = await self.async_get_variable("ChargingStation", "MaxCurrent")
            if max_a is not None:
                with contextlib.suppress(ValueError, TypeError):
                    self.data["max_current_a"] = float(max_a)
                    max_read = True
            led = await self.async_get_variable("StatusLED", "brightness")
            if led is not None:
                with contextlib.suppress(ValueError, TypeError):
                    self.data["led_brightness"] = int(float(led))
            self.async_set_updated_data(self.data)
            if max_read:
                return
            _LOGGER.debug("Wallbox max current not read yet")

    async def async_get_variable(self, component: str, variable: str) -> str | None:
        """Read a single device-model variable via GetVariables (OCPP 2.0.1)."""
        if not self.charge_point:
            return None
        try:
            response = await self._ocpp_call(
                call.GetVariables(
                    get_variable_data=[
                        GetVariableDataType(
                            component=ComponentType(name=component),
                            variable=VariableType(name=variable),
                        )
                    ]
                )
            )
            results = getattr(response, "get_variable_result", None) or []
            if not results:
                return None
            res = results[0]
            status = res.get("attribute_status") or res.get("attributeStatus")
            if status != "Accepted":
                return None
            return res.get("attribute_value") or res.get("attributeValue")
        except Exception as err:  # best-effort read
            _LOGGER.debug("GetVariables(%s.%s) failed: %s", component, variable, err)
            return None

    async def _recover_transaction_on_connect(self) -> None:
        """Recover active transaction state after wallbox connects.

        After HA restart, current_transaction_id and id_token reset to None.
        Trigger a TransactionEvent so the wallbox reports any ongoing transaction.
        """
        await asyncio.sleep(5)
        if not self.charge_point:
            return

        _LOGGER.info("🔄 Recovering transaction state on connect...")
        try:
            from ocpp.v201 import call as ocpp_call
            from ocpp.v201.enums import MessageTriggerEnumType

            response = await self._ocpp_call(
                ocpp_call.TriggerMessage(
                    requested_message=MessageTriggerEnumType.transaction_event,
                    evse={"id": 1, "connector_id": 1},
                )
            )

            _LOGGER.info("Transaction recovery trigger response: %s", response.status)
            if response.status == "Accepted":
                _LOGGER.info(
                    "✅ Transaction recovery triggered - waiting for TransactionEvent"
                )
            else:
                self._no_session_to_recover = True
                _LOGGER.info(
                    "No active transaction to recover (response: %s)", response.status
                )

        except TimeoutError:
            _LOGGER.warning("Transaction recovery trigger timed out")
        except Exception as err:
            _LOGGER.warning("Could not recover transaction state: %s", err)

    async def async_stop_server(self) -> None:
        """Stop the OCPP server."""
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            _LOGGER.info("OCPP server stopped")

    async def async_start_charging(self, status_callback=None) -> dict:
        """Start/resume charging using SetChargingProfile(32A).

        If there's an existing transaction, uses SetChargingProfile to resume.
        If no transaction, uses RequestStartTransaction to create one.

        Never reboots the wallbox on failure: an automatic reboot is a sledge-
        hammer, not a fix. Recovery via Reset stays a manual action (the Reboot
        button / async_reset_wallbox).

        Returns a dict with:
            - success: bool
            - message: str (user-friendly message)
            - action: str (what was done)
        """
        _LOGGER.info("🟢 START CHARGING REQUESTED")

        result = {
            "success": False,
            "message": "",
            "action": "failed",
        }

        # Check if wallbox is connected
        if not self.charge_point:
            result["message"] = "Wallbox not connected"
            _LOGGER.error("❌ No wallbox connected")
            return result

        charging_state = self.data.get("charging_state")
        power = self.data.get("power", 0)

        _LOGGER.info(
            "Current state: charging_state=%s, power=%sW, tx_id=%s",
            charging_state,
            power,
            self.current_transaction_id,
        )

        # Already charging?
        if charging_state == "Charging" and power > 0:
            result["success"] = True
            result["message"] = "Already charging"
            result["action"] = "already_charging"
            return result

        # If there's an existing transaction, try to resume with SetChargingProfile
        if self.current_transaction_id:
            if status_callback:
                await status_callback("Resuming charging...")

            _LOGGER.info("▶️ Transaction exists - resuming with SetChargingProfile")
            resume_result = await self.async_resume_charging()

            if resume_result["success"]:
                result["success"] = True
                result["message"] = "Charging resumed! ⚡"
                result["action"] = "resumed"
                return result
            if resume_result.get("rejected"):
                # The session exists and the wallbox answered: starting another
                # one into it does not help, and reported a false success.
                result["message"] = (
                    "The wallbox refused the current limit, so charging was not "
                    "resumed. Rebooting the wallbox clears this (issue #14)."
                )
                return result
            _LOGGER.warning(
                "Resume failed: %s - will try RequestStartTransaction",
                resume_result["message"],
            )
            # Don't nuke yet - let RequestStartTransaction try first

        if status_callback:
            await status_callback("Starting charging session...")

        _LOGGER.info("📤 Sending RequestStartTransaction...")
        try:
            # Use configured RFID token if available, otherwise no authorization
            rfid_token = self.config.get("rfid_token", "")
            if rfid_token:
                _LOGGER.info("Using the configured RFID token")
                id_token = IdTokenType(
                    id_token=rfid_token,
                    type=IdTokenEnumType.local,
                )
            else:
                _LOGGER.info("No RFID configured, using NoAuthorization")
                id_token = IdTokenType(
                    id_token="",
                    type=IdTokenEnumType.no_authorization,
                )

            response = await self._ocpp_call(
                call.RequestStartTransaction(
                    id_token=id_token,
                    remote_start_id=int(datetime.utcnow().timestamp()),
                    evse_id=1,
                )
            )

            _LOGGER.info("RequestStartTransaction response: %s", response.status)

            if response.status == RequestStartStopStatusEnumType.accepted:
                # Store the transaction ID from response if available
                if hasattr(response, "transaction_id") and response.transaction_id:
                    self.current_transaction_id = response.transaction_id
                    self.data["transaction_id"] = response.transaction_id
                    _LOGGER.info("New transaction ID: %s", response.transaction_id)

                # Wait for transaction to establish, then send SetChargingProfile to enable current
                await asyncio.sleep(2)

                max_current = self.data.get(
                    "current_limit",
                    self.config.get(CONF_MAX_CURRENT, DEFAULT_MAX_CURRENT),
                )
                _LOGGER.info(
                    "⚡ Sending SetChargingProfile(%dA) to enable current...",
                    max_current,
                )

                try:
                    # Need to get the current transaction ID (might be from response or from TransactionEvent)
                    tx_id = self.current_transaction_id or self.data.get(
                        "transaction_id"
                    )
                    if tx_id:
                        # TxDefaultProfile only (never a transaction-bound TxProfile).
                        # See _run_limit_sequence for why: a TxProfile gets stuck to
                        # a faulted transaction and orphans mid-session control.
                        ok = await self._send_charging_profile(
                            float(max_current),
                            purpose=ChargingProfilePurposeEnumType.tx_default_profile,
                            profile_id=998,
                            stack_level=0,
                        )
                        _LOGGER.info(
                            "SetChargingProfile(TxDefault %dA) accepted=%s",
                            max_current,
                            ok,
                        )

                        # Wait for charging to ramp up and request meter values
                        _LOGGER.info("⏳ Waiting 5 seconds for charging to ramp up...")
                        await asyncio.sleep(5)
                        await self.async_trigger_meter_values()

                except Exception as e:
                    _LOGGER.warning(
                        "SetChargingProfile failed: %s (charging may still work)", e
                    )

                result["success"] = True
                result["message"] = "Charging started! ⚡"
                result["action"] = "started"
            else:
                result["message"] = (
                    f"Start rejected: {response.status}. Is the car connected?"
                )
                result["action"] = "rejected"

            return result

        except TimeoutError:
            result["message"] = "Command timed out - wallbox not responding"
            _LOGGER.error("RequestStartTransaction timed out!")
        except Exception as err:
            result["message"] = f"Error: {err!s}"
            _LOGGER.error("Failed to start charging: %s", err)

        return result

    async def async_reset_wallbox(self, status_callback=None) -> dict:
        """Reset the wallbox to clear stuck transaction state.

        This sends Reset(Immediate) which:
        1. Ends any stuck transaction
        2. Reboots the wallbox (~60 seconds)
        3. After reboot, a new transaction auto-starts if cable is plugged in
        """
        _LOGGER.info("🔄 RESET WALLBOX REQUESTED")

        result = {
            "success": False,
            "message": "",
            "action": "reset",
        }

        if not self.charge_point:
            result["message"] = "Wallbox not connected"
            return result

        if status_callback:
            await status_callback("Sending reset command to wallbox...")

        try:
            response = await self._ocpp_call(call.Reset(type=ResetEnumType.immediate))

            _LOGGER.info("Reset response: %s", response.status)

            if response.status == ResetStatusEnumType.accepted:
                result["success"] = True
                result["message"] = (
                    "Reset accepted - wallbox is rebooting (~60 seconds)"
                )

                # Mark as disconnected since it will reboot
                self.data["connected"] = False
                self.current_transaction_id = None
                self.data["transaction_id"] = None
                self.async_set_updated_data(self.data)
            else:
                result["message"] = f"Reset rejected: {response.status}"

            return result

        except TimeoutError:
            result["message"] = "Reset command timed out"
            return result
        except Exception as err:
            result["message"] = f"Reset error: {err!s}"
            _LOGGER.error("Reset failed: %s", err)
            return result

    async def async_start_charging_with_reset(self, status_callback=None) -> dict:
        """Full start sequence - resets if needed, waits, then starts.

        This handles the complete flow including stuck transaction recovery.
        """
        _LOGGER.info("🚀 FULL START SEQUENCE INITIATED")

        # First try to start normally
        if status_callback:
            await status_callback("Checking wallbox status...")

        result = await self.async_start_charging(status_callback)

        # If it worked or doesn't need reset, return
        if result["success"] or not result.get("needs_reset"):
            return result

        # Need to reset first
        if status_callback:
            await status_callback("Transaction stuck - resetting wallbox...")

        reset_result = await self.async_reset_wallbox(status_callback)

        if not reset_result["success"]:
            return reset_result

        # Wait for reboot
        if status_callback:
            await status_callback("Wallbox rebooting - please wait ~60 seconds...")

        _LOGGER.info("⏳ Waiting for wallbox to reboot...")

        # Wait in chunks so we can update status
        for i in range(12):  # 12 x 5 = 60 seconds
            await asyncio.sleep(5)
            remaining = 60 - (i + 1) * 5
            if status_callback and remaining > 0:
                await status_callback(f"Wallbox rebooting - {remaining}s remaining...")

        # Wait for reconnection
        if status_callback:
            await status_callback("Waiting for wallbox to reconnect...")

        # Wait up to 30 more seconds for reconnection
        for i in range(6):
            await asyncio.sleep(5)
            if self.data.get("connected") and self.current_transaction_id:
                _LOGGER.info("✅ Wallbox reconnected with new transaction")
                break

        if not self.data.get("connected"):
            return {
                "success": False,
                "message": "Wallbox did not reconnect after reset. Check the wallbox.",
                "action": "reconnect_failed",
            }

        # Now try to start again
        if status_callback:
            await status_callback("Sending start command...")

        return await self.async_start_charging(status_callback)

    async def async_pause_charging(self) -> dict:
        """Pause charging via SetChargingProfile(0A) - EVCC-style.

        This pauses charging without ending the transaction!
        Much better than RequestStopTransaction which creates stuck states.

        Never reboots the wallbox on failure: an automatic reboot is a sledge-
        hammer, not a fix. Recovery via Reset stays a manual action (the Reboot
        button / async_reset_wallbox).

        No ClearChargingProfile is sent before the 0 A profile, and none before
        the resume either (issue #14). Pause and resume used to wipe every
        profile mid-session and then install a new one; they were the only paths
        that did. The "every limit is rejected until reboot" lockout seen on
        2.0.2 (2026-12-13) came right after a pause and a resume, while the
        plain in-place replacement of id 998 used by limit changes was accepted
        hundreds of times per session. Pause and resume now use that same
        in-place replacement. Not yet confirmed on hardware to stop the lockout.
        """
        _LOGGER.info("⏸️ PAUSE CHARGING - SetChargingProfile(0A)")

        result = {"success": False, "message": "", "action": "failed"}

        if not self.charge_point:
            result["message"] = "Wallbox not connected"
            # Can't nuke if not connected
            return result

        if not self.current_transaction_id:
            result["message"] = "No active charging session"
            return result

        # Refresh meter values before checking power (may be stale)
        await self.async_trigger_meter_values()

        # Check if already paused (power is 0 AND charging state confirms it)
        power = self.data.get("power", 0) or 0
        charging_state = self.data.get("charging_state", "")
        if power == 0 and charging_state not in ("Charging", "EVDetected"):
            result["success"] = True
            result["message"] = "Charging already paused"
            result["action"] = "already_paused"
            _LOGGER.info(
                "Already at 0W (state=%s) - no need to send pause command",
                charging_state,
            )
            return result

        _LOGGER.info(
            "Using transaction_id: %s (power=%sW)", self.current_transaction_id, power
        )

        try:
            # No ClearChargingProfile first: the 0 A profile replaces id 998 in
            # place, exactly like a limit change (issue #14, see docstring).
            start_time = _profile_start_schedule()

            schedule = ChargingScheduleType(
                id=1,
                start_schedule=start_time,
                charging_rate_unit=ChargingRateUnitEnumType.amps,
                charging_schedule_period=[
                    ChargingSchedulePeriodType(start_period=0, limit=0.0)
                ],
            )

            # TxDefaultProfile only (never a transaction-bound TxProfile): a
            # TxProfile gets stuck to a faulted transaction and orphans control.
            # See _run_limit_sequence.
            profile = ChargingProfileType(
                id=998,
                stack_level=0,
                charging_profile_purpose=ChargingProfilePurposeEnumType.tx_default_profile,
                charging_profile_kind=ChargingProfileKindEnumType.absolute,
                charging_schedule=[schedule],
            )

            response = await self._ocpp_call(
                call.SetChargingProfile(evse_id=1, charging_profile=profile)
            )

            _LOGGER.info("Pause response: %s", response.status)

            # Log additional status info if available
            if hasattr(response, "status_info") and response.status_info:
                _LOGGER.info(
                    "Pause status_info: reason=%s, additional=%s",
                    response.status_info.get("reason_code", "N/A"),
                    response.status_info.get("additional_info", "N/A"),
                )

            if response.status == "Accepted":
                self._pause_profile_installed = True
                result["success"] = True
                result["message"] = "Charging paused"
                result["action"] = "paused"
            else:
                reason = ""
                if hasattr(response, "status_info") and response.status_info:
                    reason = f" ({response.status_info.get('reason_code', '')})"
                result["message"] = f"Pause rejected: {response.status}{reason}"

            return result

        except TimeoutError:
            _LOGGER.error("Pause command timed out!")
            result["message"] = "Command timed out"
            return result

        except Exception as err:
            _LOGGER.error("Failed to pause: %s", err)
            result["message"] = f"Error: {err!s}"
            return result

    async def async_resume_charging(self, current_limit: float | None = None) -> dict:
        """Resume charging via SetChargingProfile - EVCC-style.

        Args:
            current_limit: Current limit in Amps. If None, uses the tracked user preference.
        """
        # Use tracked user preference if no limit specified
        if current_limit is None:
            current_limit = self.data.get(
                "current_limit", self.config.get(CONF_MAX_CURRENT, DEFAULT_MAX_CURRENT)
            )

        _LOGGER.info("▶️ RESUME CHARGING - SetChargingProfile(%dA)", current_limit)

        result = {"success": False, "message": ""}

        if not self.charge_point:
            result["message"] = "Wallbox not connected"
            return result

        if not self.current_transaction_id:
            result["message"] = "No active session - try starting first"
            return result

        _LOGGER.info("Using transaction_id: %s", self.current_transaction_id)

        last = self._last_resume
        if (
            last
            and last[0] == self.current_transaction_id
            and last[1] == float(current_limit)
            and time.monotonic() - last[2] < RESUME_REPEAT_WINDOW
        ):
            _LOGGER.info(
                "Resume to %sA was accepted %.0f s ago; not sent again",
                current_limit,
                time.monotonic() - last[2],
            )
            result["success"] = True
            result["message"] = f"Charging resumed at {current_limit}A"
            return result

        try:
            # No ClearChargingProfile first: the limit replaces the 0 A pause
            # profile (id 998) in place (issue #14, see async_pause_charging).
            # TxDefaultProfile only (never a transaction-bound TxProfile): a
            # TxProfile gets stuck to a faulted transaction and orphans control.
            # See _run_limit_sequence.
            ok = await self._send_charging_profile(
                float(current_limit),
                purpose=ChargingProfilePurposeEnumType.tx_default_profile,
                profile_id=998,
                stack_level=0,
            )
            _LOGGER.info("Resume (TxDefault %sA) accepted=%s", current_limit, ok)

            if ok:
                self._last_resume = (
                    self.current_transaction_id,
                    float(current_limit),
                    time.monotonic(),
                )
                result["success"] = True
                result["message"] = f"Charging resumed at {current_limit}A"

                # Trigger meter values refresh after 3 seconds so power reading updates
                async def delayed_refresh():
                    await asyncio.sleep(3)
                    await self.async_trigger_meter_values()

                asyncio.create_task(delayed_refresh())
            else:
                result["rejected"] = True
                result["message"] = "Resume rejected: TxDefaultProfile not accepted"

            return result

        except TimeoutError:
            result["message"] = "Command timed out"
            return result
        except Exception as err:
            result["message"] = f"Error: {err!s}"
            _LOGGER.error("Failed to resume: %s", err)
            return result

    async def async_stop_charging(self) -> dict:
        """Stop/pause charging using SetChargingProfile(0A).

        This pauses charging WITHOUT ending the transaction, so we can resume later.
        Much better than RequestStopTransaction which puts the charger in Finishing
        state and prevents restart.

        Never reboots the wallbox on failure (see async_pause_charging).

        Returns a dict with:
            - success: bool
            - message: str (user-friendly message)
            - action: str (what was done: paused, etc.)
        """
        _LOGGER.info("⏹️ STOP CHARGING - SetChargingProfile(0A)")
        return await self.async_pause_charging()

    async def _send_charging_profile(
        self,
        limit: float,
        *,
        purpose: ChargingProfilePurposeEnumType,
        profile_id: int,
        stack_level: int,
        transaction_id: str | None = None,
    ) -> bool:
        """Build and send a SetChargingProfile, returning True if accepted.

        Shared by the TxDefaultProfile (applies from the start of every session,
        no transaction needed) and TxProfile (active session) code paths.
        """
        self._last_resume = None
        start_time = _profile_start_schedule()

        schedule = ChargingScheduleType(
            id=1,
            start_schedule=start_time,
            charging_rate_unit=ChargingRateUnitEnumType.amps,
            charging_schedule_period=[
                ChargingSchedulePeriodType(start_period=0, limit=float(limit))
            ],
        )

        profile_kwargs: dict[str, Any] = {}
        if transaction_id is not None:
            profile_kwargs["transaction_id"] = transaction_id

        profile = ChargingProfileType(
            id=profile_id,
            stack_level=stack_level,
            charging_profile_purpose=purpose,
            charging_profile_kind=ChargingProfileKindEnumType.absolute,
            charging_schedule=[schedule],
            **profile_kwargs,
        )

        _LOGGER.debug(
            "Sending SetChargingProfile: evse=1, id=%s, purpose=%s, tx=%s, limit=%sA",
            profile_id,
            purpose,
            transaction_id,
            limit,
        )

        response = await self._ocpp_call(
            call.SetChargingProfile(evse_id=1, charging_profile=profile)
        )

        status_str = str(response.status)
        accepted = status_str == "Accepted" or "accepted" in status_str.lower()
        if accepted:
            if profile_id == 998 and limit > 0:
                self._pause_profile_installed = False
            _LOGGER.info("✅ %s set to %sA - accepted by wallbox", purpose, limit)
        else:
            # Surface the wallbox's own reason for the rejection - essential to
            # debug firmware-specific refusals (issue #14). Since v2.0.0 only a
            # TxDefaultProfile is sent (no per-session TxProfile), so a rejected
            # TxDefaultProfile means the limit did NOT take effect - never claim
            # "the per-session profile still applies".
            reason = ""
            status_info = getattr(response, "status_info", None)
            if status_info:
                if isinstance(status_info, dict):
                    reason = (
                        f" (reason={status_info.get('reason_code', '?')},"
                        f" info={status_info.get('additional_info', '')})"
                    )
                else:
                    reason = f" (status_info={status_info})"
            if self.current_transaction_id and (
                self._profiles_logged_for != self.current_transaction_id
            ):
                # Once per session: what the wallbox has installed when it starts
                # to refuse is the data needed to find the cause (issue #14).
                self._profiles_logged_for = self.current_transaction_id
                asyncio.create_task(self._log_installed_profiles())
            _LOGGER.warning(
                "⚠️ %s (%sA) rejected by wallbox: %s%s",
                purpose,
                limit,
                response.status,
                reason,
            )
        return accepted

    async def async_set_current_limit(self, limit: float) -> bool:
        """Set charging current limit via SetChargingProfile.

        Sends a TxDefaultProfile so the limit also applies from the very start of
        the next session (fixes the cold-start overshoot, issue #15), plus a
        TxProfile bound to the active transaction so it takes effect immediately
        on the current session.

        The OCPP sequence runs shielded from cancellation. HA cancels in-flight
        service calls when e.g. a ``mode: restart`` automation re-triggers; an
        abort between ClearChargingProfile and SetChargingProfile left the
        wallbox with no profile at all, and the wallbox's late reply was
        orphaned in the ocpp response queue ("Ignoring response with unknown
        unique id"). The shield lets the sequence finish in the background
        while the cancellation still propagates to the caller.

        Args:
            limit: Current limit in Amps (max = full speed)

        Returns:
            True if at least one profile was accepted, False otherwise
        """
        if not self.charge_point:
            _LOGGER.error("❌ No wallbox connected - cannot set current limit")
            return False
        return await asyncio.shield(self._set_current_limit(limit))

    async def _set_current_limit(self, limit: float) -> bool:
        """Run the clear/set profile sequence (see async_set_current_limit).

        ``_limit_lock`` serialises whole sequences: a shielded sequence that
        outlived its cancelled caller must not interleave with the next one,
        or the newer SetChargingProfile reuses ids 999/998 without a Clear in
        between and the Delta firmware rejects it as a duplicate.
        """
        async with self._limit_lock:
            return await self._run_limit_sequence(limit)

    async def _run_limit_sequence(self, limit: float) -> bool:
        """Install the current limit as a TxDefaultProfile only (no TxProfile).

        Why not a transaction-bound TxProfile: the Delta Gen 4 firmware leaves an
        installed TxProfile in place after a SuspendedEVSE/fault event and then
        refuses to clear or replace it — ClearChargingProfile returns "Unknown"
        (by id AND by criteria) and a duplicate SetChargingProfile is "Rejected".
        The transaction becomes "orphaned": every subsequent mid-session limit
        change is silently rejected until the wallbox is rebooted. Measured live
        2026-08-29 at 53% SoC: GetChargingProfiles showed a stuck id=999 27 A
        TxProfile bound to the running transaction; the car drew 23.8 A while
        every 8/10/27 A change was Rejected. The whole #14/#18/#24 TxProfile
        machinery is what created the profile that gets stuck.

        A TxDefaultProfile is not bound to a transaction, so nothing can pin
        itself to a dead/faulted transaction. This Delta accepts and (per the
        composite schedule) applies it, and it is the approach EVCC uses across
        many wallboxes. We therefore install ONLY a TxDefaultProfile and never a
        TxProfile — no transaction id is needed or sent.
        """
        _LOGGER.info("⚡ Setting current limit to %sA (TxDefaultProfile)", limit)

        try:
            ok = await self._send_charging_profile(
                limit,
                purpose=ChargingProfilePurposeEnumType.tx_default_profile,
                profile_id=998,
                stack_level=0,
            )
            if ok:
                # Track the new limit for future start/resume/connect operations
                self.data["current_limit"] = limit
                self.limit_pending = False
                self.async_set_updated_data(self.data)
                return True

            # Report failure loudly: the caller (load management) must know the
            # limit did not take, or it will trust a limit the car is not on.
            _LOGGER.error(
                "❌ Current limit %sA not applied: TxDefaultProfile rejected", limit
            )
            return False

        except TimeoutError:
            _LOGGER.error("❌ Set current limit timed out - wallbox not responding!")
            return False
        except Exception as err:
            _LOGGER.error("❌ Failed to set current limit: %s", err, exc_info=True)
            return False

    async def async_apply_limit_on_transaction_start(self) -> None:
        """Push the configured limit right when a session starts (issue #15).

        Without this the wallbox charges at full power until the next poll picks
        up the transaction, which can trip the supplier's main breaker.
        """
        limit = self.data.get("current_limit")
        if not limit:
            return
        _LOGGER.info("🚀 Transaction started - applying %sA immediately", limit)
        await self.async_set_current_limit(limit)

    async def async_restore_limit_after_paused_session(self) -> None:
        """Replace the 0 A pause TxDefaultProfile once its session has ended.

        Only runs after a session ended while paused (issue #36); the normal
        flow is untouched. With no transaction active this is the same idle
        TxDefaultProfile install as _apply_default_limit_on_connect.
        """
        if not self.charge_point or not self._pause_profile_installed:
            return
        limit = self.data.get("current_limit")
        if not limit:
            return
        _LOGGER.info(
            "Session ended while paused - restoring TxDefaultProfile to %sA so "
            "the next session does not start at 0A",
            limit,
        )
        try:
            await self._send_charging_profile(
                float(limit),
                purpose=ChargingProfilePurposeEnumType.tx_default_profile,
                profile_id=998,
                stack_level=0,
            )
        except Exception as err:
            # Best-effort - Start charging and a limit change still restore it.
            _LOGGER.warning("Could not restore TxDefaultProfile after pause: %s", err)

    async def _apply_default_limit_on_connect(self) -> None:
        """Install the TxDefaultProfile after the wallbox connects (issue #15).

        Ensures the very first session after a (re)connect already starts at the
        configured limit instead of full power.
        """
        # Let the connection settle and the pause/resume config run first.
        await asyncio.sleep(5)
        if not self.charge_point:
            return
        # If a session is already running, the wallbox still holds the
        # TxDefaultProfile it accepted before this OCPP reconnect (it survives
        # the reconnect), so re-pushing it here is redundant - and the Delta
        # Gen 4 firmware rejects this post-reconnect re-push mid-session
        # (issue #14): one benign Rejected per reconnect. _recover_transaction_
        # on_connect runs in parallel and only sets current_transaction_id once
        # the wallbox re-reports the transaction. Wait for that, or for the
        # wallbox to say there is none: a fixed 5 s was too short when the box
        # answered slowly, and the configured maximum went into a running session.
        for _ in range(ON_CONNECT_RECOVERY_CHECKS):
            if self._no_session_to_recover:
                break
            if self.current_transaction_id:
                _LOGGER.debug(
                    "Skipping on-connect TxDefaultProfile: transaction %s "
                    "already active, its limit still applies",
                    self.current_transaction_id,
                )
                if not self.limit_pending:
                    await self._adopt_enforced_limit()
                return
            await asyncio.sleep(0.5)
        limit = self.data.get("current_limit")
        if not limit:
            return
        try:
            await self._send_charging_profile(
                limit,
                purpose=ChargingProfilePurposeEnumType.tx_default_profile,
                profile_id=998,
                stack_level=0,
            )
        except Exception as err:
            # Best-effort - never let this block the connection handler.
            _LOGGER.warning("Could not install TxDefaultProfile on connect: %s", err)

    async def _adopt_enforced_limit(self) -> None:
        """Align ``current_limit`` with the limit the wallbox is enforcing.

        After a reconnect into a running session nothing is re-sent, but
        ``current_limit`` was reset to the configured maximum when the
        integration (re)started. Without this the slider shows a limit the car
        is not on, and a load balancer that reads it acts on a wrong value.
        A 0 A (paused) schedule is not adopted: it is a pause, not a limit.
        """
        enforced = await self.async_get_composite_schedule()
        if enforced and enforced > 0 and not self.limit_pending:
            self.data["current_limit"] = int(enforced)
            self.async_set_updated_data(self.data)

    async def async_trigger_meter_values(self) -> bool:
        """Trigger wallbox to send meter values immediately.

        This uses TriggerMessage to request the wallbox send current meter readings.
        Useful for debugging or getting fresh data.
        """
        if not self.charge_point:
            _LOGGER.error("No wallbox connected")
            return False

        _LOGGER.info("🔄 Triggering meter values update...")

        try:
            from ocpp.v201 import call as ocpp_call
            from ocpp.v201.enums import MessageTriggerEnumType

            response = await self._ocpp_call(
                ocpp_call.TriggerMessage(
                    requested_message=MessageTriggerEnumType.meter_values,
                    evse={"id": 1, "connector_id": 1},
                )
            )

            _LOGGER.info("TriggerMessage response: %s", response.status)
            return response.status == "Accepted"

        except TimeoutError:
            _LOGGER.error("TriggerMessage timed out!")
            return False
        except Exception as err:
            _LOGGER.error("Failed to trigger meter values: %s", err, exc_info=True)
            return False

    async def async_get_composite_schedule(self) -> float | None:
        """Ask the wallbox what current limit it is ACTUALLY enforcing.

        The ``number`` entity shows what HA *asked* for; it lies when the wallbox
        did not apply it. GetCompositeSchedule returns the box's own computed
        schedule, so we expose the truth (issue #25). Stores the first-period
        limit in ``data['enforced_limit_a']`` and returns it.
        """
        if not self.charge_point:
            return None
        try:
            from ocpp.v201 import call as ocpp_call
            from ocpp.v201.enums import ChargingRateUnitEnumType

            response = await self._ocpp_call(
                ocpp_call.GetCompositeSchedule(
                    duration=300,
                    evse_id=1,
                    charging_rate_unit=ChargingRateUnitEnumType.amps,
                )
            )
            schedule = getattr(response, "schedule", None)
            if not schedule:
                return None
            periods = schedule.get("charging_schedule_period") or []
            if not periods:
                return None
            limit = periods[0].get("limit")
            self.data["enforced_limit_a"] = limit
            self.async_set_updated_data(self.data)
            return limit
        except Exception as err:  # best-effort diagnostic poll
            _LOGGER.debug("GetCompositeSchedule failed (OK to ignore): %s", err)
            return None

    async def async_get_charging_profiles(self) -> bool:
        """Ask the wallbox which charging profiles it has installed.

        The reply arrives asynchronously as ReportChargingProfiles (see
        ``on_report_charging_profiles``), which stores them and flags a stuck
        transaction-bound TxProfile. Used on connect for diagnostics (issue #25).
        """
        if not self.charge_point:
            return False
        try:
            from ocpp.v201 import call as ocpp_call
            from ocpp.v201.datatypes import ChargingProfileCriterionType

            # Reset the accumulator so a fresh report is not merged with a stale one.
            self.data["installed_profiles"] = []
            response = await self._ocpp_call(
                ocpp_call.GetChargingProfiles(
                    request_id=1,
                    charging_profile=ChargingProfileCriterionType(),
                    evse_id=1,
                )
            )
            return getattr(response, "status", None) == "Accepted"
        except Exception as err:  # best-effort diagnostic
            _LOGGER.debug("GetChargingProfiles failed (OK to ignore): %s", err)
            return False

    async def _log_installed_profiles(self) -> None:
        """Log the charging profiles the wallbox has installed (issue #14)."""
        if not await self.async_get_charging_profiles():
            _LOGGER.warning("Could not read the installed charging profiles")
            return
        await asyncio.sleep(PROFILE_REPORT_WAIT)  # the report arrives on its own
        summary = [
            _profile_summary(p) for p in self.data.get("installed_profiles") or []
        ]
        needs = (
            f"{time.monotonic() - self._last_charging_needs:.0f} s ago"
            if self._last_charging_needs is not None
            else "not seen"
        )
        _LOGGER.warning(
            "Charging profiles installed on the wallbox after the rejection "
            "(session %s, last EV charging needs %s): %s",
            self.current_transaction_id,
            needs,
            summary or "none",
        )

    async def async_set_led_brightness(self, brightness: int) -> bool:
        """Set LED brightness via SetVariables (0-100%).

        Uses OCPP 2.0.1 SetVariables command to configure the wallbox LED.
        """
        if not self.charge_point:
            _LOGGER.error("No wallbox connected")
            return False

        # Clamp value to valid range
        brightness = max(0, min(100, brightness))

        _LOGGER.info("Setting LED brightness to %d%%", brightness)

        try:
            set_var = SetVariableDataType(
                attribute_type=AttributeEnumType.actual,
                attribute_value=str(brightness),
                component=ComponentType(name="StatusLED"),
                variable=VariableType(name="brightness"),
            )

            response = await self._ocpp_call(
                call.SetVariables(set_variable_data=[set_var])
            )

            # Check result
            if response.set_variable_result:
                result = response.set_variable_result[0]
                status = result.get("attribute_status", "Unknown")
                _LOGGER.info("Set LED brightness response: %s", status)

                if status == "Accepted":
                    return True
                # Log rejection reason if available
                status_info = result.get("attribute_status_info", {})
                reason = (
                    status_info.get("reason_code", "")
                    if isinstance(status_info, dict)
                    else ""
                )
                _LOGGER.warning("LED brightness rejected: %s %s", status, reason)
                return False

            return False

        except TimeoutError:
            _LOGGER.error("Set LED brightness timed out!")
            return False
        except Exception as err:
            _LOGGER.error("Failed to set LED brightness: %s", err)
            return False

"""Number platform for BMW Wallbox.

Author: João Belo
Independent open-source project for BMW-branded Delta Electronics wallboxes.
Not affiliated with BMW, Delta Electronics, or any other company.
"""

from __future__ import annotations

import logging

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfElectricCurrent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_MAX_CURRENT, DEFAULT_MAX_CURRENT, DOMAIN, NUMBER_CURRENT_LIMIT
from .coordinator import BMWWallboxCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BMW Wallbox number entities."""
    coordinator: BMWWallboxCoordinator = hass.data[DOMAIN][entry.entry_id]

    async_add_entities(
        [
            BMWWallboxCurrentLimitNumber(coordinator, entry),
            BMWWallboxLedBrightnessNumber(coordinator, entry),
        ]
    )


class BMWWallboxCurrentLimitNumber(CoordinatorEntity, NumberEntity):
    """Number entity for charging current limit.

    This slider allows users to set the charging current limit (in Amps).
    The value is used when starting or resuming charging sessions.
    If there's an active charging session, changing the slider will
    immediately update the wallbox.
    """

    _attr_native_min_value = 6  # Minimum safe charging current
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:current-ac"
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE

    def __init__(
        self,
        coordinator: BMWWallboxCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the number entity."""
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{NUMBER_CURRENT_LIMIT}"
        self._attr_name = "Charging Current Limit"
        # Device info for grouping
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.data["charge_point_id"])},
            "name": "BMW Wallbox",
            "manufacturer": coordinator.device_info.get("vendor", "BMW"),
            "model": coordinator.device_info.get("model", "EIAW-E22KTSE6B04"),
            "sw_version": coordinator.device_info.get("firmware_version"),
            "serial_number": coordinator.device_info.get("serial_number"),
        }

    def _configured_max(self) -> float:
        """The 'Maximum Current (A)' from the config entry."""
        return self._entry.options.get(
            CONF_MAX_CURRENT,
            self._entry.data.get(CONF_MAX_CURRENT, DEFAULT_MAX_CURRENT),
        )

    @property
    def native_max_value(self) -> float:
        """Slider ceiling - the configured 'Maximum Current (A)'.

        That option defaults from the wallbox-reported max in the options flow,
        so the ceiling tracks the hardware limit while staying user-overridable.
        """
        return self._configured_max()

    @property
    def native_value(self) -> float:
        """Return current limit value."""
        return self.coordinator.data.get("current_limit", self._configured_max())

    async def async_set_native_value(self, value: float) -> None:
        """Set new current limit.

        Updates the tracked value immediately for UI responsiveness.
        If there's an active charging session, also sends the command to the
        wallbox and reverts the slider if the wallbox rejects it, so the value
        never claims a limit the car is not actually on (a load balancer reads
        this number and would otherwise trust a rejected limit and never retry).
        """
        int_value = int(value)
        previous_value = self.coordinator.data.get("current_limit")

        # Update tracked value immediately (for UI responsiveness)
        self.coordinator.data["current_limit"] = int_value
        self.coordinator.async_set_updated_data(self.coordinator.data)

        # If there's an active transaction, also send to wallbox. While the
        # wallbox is offline nothing can be sent: keep it pending instead of
        # reporting a rejection the wallbox never made.
        if (
            self.coordinator.current_transaction_id
            and self.coordinator.data.get("connected") is not False
        ):
            success = await self.coordinator.async_set_current_limit(int_value)
            if not success:
                # The wallbox rejected it: revert so the slider reflects the
                # limit the car is actually on, not the one we wanted.
                self.coordinator.data["current_limit"] = previous_value
                self.coordinator.async_set_updated_data(self.coordinator.data)
                _LOGGER.warning(
                    "Wallbox rejected current limit %sA; reverted to %sA",
                    int_value,
                    previous_value,
                )
        else:
            # No session known yet (idle, or just reconnected and the running
            # session not recovered): send it as soon as a session is known.
            self.coordinator.limit_pending = True


class BMWWallboxLedBrightnessNumber(CoordinatorEntity, NumberEntity):
    """LED brightness control (0-100%) via the OCPP device model (feature #5).

    Reads StatusLedBrightness with GetVariables on connect and writes it with
    the existing SetVariables path.
    """

    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 5
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:led-on"
    _attr_native_unit_of_measurement = "%"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: BMWWallboxCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the LED brightness number."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_led_brightness"
        self._attr_name = "LED Brightness"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.data["charge_point_id"])},
            "name": "BMW Wallbox",
            "manufacturer": coordinator.device_info.get("vendor", "BMW"),
            "model": coordinator.device_info.get("model", "EIAW-E22KTSE6B04"),
            "sw_version": coordinator.device_info.get("firmware_version"),
            "serial_number": coordinator.device_info.get("serial_number"),
        }

    @property
    def native_value(self) -> float | None:
        """Return the last known LED brightness (%)."""
        return self.coordinator.data.get("led_brightness")

    async def async_set_native_value(self, value: float) -> None:
        """Set the LED brightness on the wallbox."""
        if await self.coordinator.async_set_led_brightness(int(value)):
            self.coordinator.data["led_brightness"] = int(value)
            self.coordinator.async_set_updated_data(self.coordinator.data)
        else:
            _LOGGER.warning("Failed to set LED brightness to %s%%", int(value))

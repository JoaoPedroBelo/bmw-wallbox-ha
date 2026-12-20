"""Config flow for BMW Wallbox integration."""

from __future__ import annotations

import ipaddress
import logging
import os
from typing import Any

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.exceptions import HomeAssistantError
import voluptuous as vol

from .const import (
    CONF_ALLOWED_ADDRESS,
    CONF_CHARGE_POINT_ID,
    CONF_MAX_CURRENT,
    CONF_PORT,
    CONF_RFID_TOKEN,
    CONF_SCAN_INTERVAL,
    CONF_SSL_CERT,
    CONF_SSL_KEY,
    DEFAULT_MAX_CURRENT,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PORT, default=DEFAULT_PORT): int,
        vol.Required(CONF_SSL_CERT, default="/ssl/fullchain.pem"): str,
        vol.Required(CONF_SSL_KEY, default="/ssl/privkey.pem"): str,
        vol.Required(CONF_CHARGE_POINT_ID): str,
        vol.Optional(CONF_RFID_TOKEN, default=""): str,
        vol.Optional(CONF_MAX_CURRENT, default=DEFAULT_MAX_CURRENT): vol.All(
            vol.Coerce(int), vol.Range(min=6, max=63)
        ),
        vol.Optional(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): vol.All(
            vol.Coerce(int), vol.Range(min=5, max=60)
        ),
    }
)


async def validate_input(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """Validate the user input allows us to connect."""

    # Validate port range
    if not 1 <= data[CONF_PORT] <= 65535:
        raise InvalidPort

    # Validate SSL certificate files exist
    if not os.path.isfile(data[CONF_SSL_CERT]):
        raise InvalidSSLCert(f"Certificate file not found: {data[CONF_SSL_CERT]}")

    if not os.path.isfile(data[CONF_SSL_KEY]):
        raise InvalidSSLKey(f"Key file not found: {data[CONF_SSL_KEY]}")

    # Return info to store in the config entry
    return {
        "title": f"BMW Wallbox ({data[CONF_CHARGE_POINT_ID]})",
        "unique_id": data[CONF_CHARGE_POINT_ID],
    }


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for BMW Wallbox."""

    VERSION = 2

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,  # noqa: ARG004
    ) -> config_entries.OptionsFlow:
        """Get the options flow for this handler."""
        return OptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                info = await validate_input(self.hass, user_input)
            except InvalidPort:
                errors["base"] = "invalid_port"
            except InvalidSSLCert:
                errors["base"] = "invalid_ssl_cert"
            except InvalidSSLKey:
                errors["base"] = "invalid_ssl_key"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                # Check if already configured
                await self.async_set_unique_id(info["unique_id"])
                self._abort_if_unique_id_configured()

                return self.async_create_entry(title=info["title"], data=user_input)

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_DATA_SCHEMA, errors=errors
        )


class InvalidPort(HomeAssistantError):
    """Error to indicate invalid port."""


class InvalidSSLCert(HomeAssistantError):
    """Error to indicate invalid SSL certificate."""


class InvalidSSLKey(HomeAssistantError):
    """Error to indicate invalid SSL key."""


class OptionsFlow(config_entries.OptionsFlow):
    """Handle options flow for BMW Wallbox."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage the options."""
        errors: dict[str, str] = {}
        if user_input is not None:
            address = user_input.get(CONF_ALLOWED_ADDRESS, "").strip()
            try:
                if address:
                    ipaddress.ip_network(address, strict=False)
            except ValueError:
                errors[CONF_ALLOWED_ADDRESS] = "invalid_address"
            else:
                data = {**user_input, CONF_ALLOWED_ADDRESS: address}
                return self.async_create_entry(title="", data=data)

        # After an error the form keeps what was typed
        saved = {**self.config_entry.options, **(user_input or {})}
        current_rfid = saved.get(
            CONF_RFID_TOKEN,
            self.config_entry.data.get(CONF_RFID_TOKEN, ""),
        )
        # The wallbox-reported max (GetVariables MaxCurrent, stored on the
        # coordinator) is the hard ceiling for "Maximum Current (A)": you can pick
        # any limit between the 6 A minimum and whatever the box reports. If the
        # box says 25 A you cannot go above 25; if it reported 300 the slider would
        # go to 300. Until the box has reported, fall back to a generous 63 A.
        domain_data = self.hass.data.get(DOMAIN) or {}
        coordinator = (
            domain_data.get(self.config_entry.entry_id) if domain_data else None
        )
        wallbox_max = coordinator.data.get("max_current_a") if coordinator else None
        max_ceiling = int(wallbox_max) if wallbox_max else 63

        configured_max = saved.get(
            CONF_MAX_CURRENT,
            int(wallbox_max)
            if wallbox_max
            else self.config_entry.data.get(CONF_MAX_CURRENT, DEFAULT_MAX_CURRENT),
        )
        # Never present a default above the ceiling the box allows.
        current_max = max(6, min(int(configured_max), max_ceiling))
        current_scan = saved.get(
            CONF_SCAN_INTERVAL,
            self.config_entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_RFID_TOKEN, default=current_rfid): str,
                    vol.Optional(CONF_MAX_CURRENT, default=current_max): vol.All(
                        vol.Coerce(int), vol.Range(min=6, max=max_ceiling)
                    ),
                    vol.Optional(CONF_SCAN_INTERVAL, default=current_scan): vol.All(
                        vol.Coerce(int), vol.Range(min=5, max=60)
                    ),
                    # A suggested value, not a default: a default cannot be cleared
                    vol.Optional(
                        CONF_ALLOWED_ADDRESS,
                        description={
                            "suggested_value": saved.get(CONF_ALLOWED_ADDRESS, "")
                        },
                    ): str,
                }
            ),
            errors=errors,
        )

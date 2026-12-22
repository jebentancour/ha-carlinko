"""Config flow: with an account (email + password + region -> login -> auto-detect vehicle) or
offline (Bluetooth name or scan -> model)."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant import data_entry_flow
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from . import ble
from .api import CarLinkoClient
from .capabilities import VehicleInfo
from .cloud import (
    CarLinkoAccountNotFoundError,
    CarLinkoAuthError,
    CarLinkoConnectionError,
)
from .const import (
    CONF_ADAPTIVE_POLLING,
    CONF_BLE_ADDRESS,
    CONF_BLE_NAME,
    CONF_COMBINE_WINDOWS,
    CONF_DEVICE_SN,
    CONF_MAX_POLL_INTERVAL,
    CONF_MIN_POLL_INTERVAL,
    CONF_MODEL,
    CONF_REGION,
    CONF_SCAN_INTERVAL,
    CONF_SETUP_MODE,
    CONF_TELEMETRY_ONLY,
    CONF_TRANSPORT_MODE,
    CONF_USER_ID,
    CONF_VEHICLE_BRAND,
    CONF_VEHICLE_ID,
    CONF_VEHICLE_IMG_FRONT,
    CONF_VEHICLE_IMG_SIDE,
    CONF_VEHICLE_IMG_TOP,
    CONF_VEHICLE_MODEL,
    CONF_VEHICLE_PLATE,
    CONF_VIN,
    CONF_WEBSOCKET,
    DEFAULT_COMBINE_WINDOWS,
    DEFAULT_MAX_POLL_INTERVAL,
    DEFAULT_REGION,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_TELEMETRY_ONLY,
    DEFAULT_TRANSPORT_MODE,
    DEFAULT_WEBSOCKET,
    DOMAIN,
    MIN_SCAN_INTERVAL,
    REGIONS,
    SETUP_ACCOUNT,
    SETUP_OFFLINE,
    TRANSPORT_BLE,
    TRANSPORT_MODES,
)
from .models import DEFAULT_MODEL, MODELS, get_model
from .redact import redact_traceback

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Required(CONF_REGION, default=DEFAULT_REGION): SelectSelector(
            SelectSelectorConfig(options=list(REGIONS), mode=SelectSelectorMode.DROPDOWN, translation_key="region")
        ),
    }
)


class CarLinkoConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a CarLinko config flow."""

    VERSION = 1

    def __init__(self) -> None:
        self._email: str | None = None
        self._password: str | None = None
        self._region: str = DEFAULT_REGION
        self._vehicles: list[VehicleInfo] = []
        self._reauth_entry: ConfigEntry | None = None
        self._client: CarLinkoClient | None = None
        # Offline setup: T-box names found over BLE (name -> address) and the one chosen.
        self._discovered: dict[str, str] = {}
        self._ble_name: str | None = None
        self._ble_address: str | None = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> Any:
        return self.async_show_menu(step_id="user", menu_options=[SETUP_ACCOUNT, SETUP_OFFLINE])

    async def async_step_account(self, user_input: dict[str, Any] | None = None) -> Any:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._email = user_input[CONF_EMAIL]
            self._password = user_input[CONF_PASSWORD]
            self._region = user_input[CONF_REGION] or DEFAULT_REGION

            session = async_get_clientsession(self.hass)
            client = CarLinkoClient(session, self._email, self._password, self._region, self.hass.config.time_zone)
            try:
                await client.login()
                self._vehicles = await client.get_vehicles()
                self._client = client
            except CarLinkoAccountNotFoundError:
                errors["base"] = "account_not_found"
            except CarLinkoAuthError:
                errors["base"] = "invalid_auth"
            except CarLinkoConnectionError as err:
                _LOGGER.warning("Could not reach CarLinko region %s: %s", self._region, err)
                errors["base"] = "cannot_connect"
            except Exception as err:
                _LOGGER.error(
                    "Unexpected error talking to CarLinko region %s\n%s", self._region, redact_traceback(err)
                )
                errors["base"] = "unknown"
            else:
                if not self._vehicles:
                    errors["base"] = "no_vehicles"
                elif len(self._vehicles) == 1:
                    return await self._finish(self._vehicles[0])
                else:
                    return await self.async_step_pick_vehicle()

        return self.async_show_form(step_id="account", data_schema=STEP_USER_SCHEMA, errors=errors)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> Any:
        """Login was rejected with the stored password: ask for a new one."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> Any:
        entry = self._reauth_entry
        errors: dict[str, str] = {}
        if user_input is not None:
            session = async_get_clientsession(self.hass)
            client = CarLinkoClient(
                session,
                entry.data[CONF_EMAIL],
                user_input[CONF_PASSWORD],
                entry.data[CONF_REGION],
                self.hass.config.time_zone,
            )
            try:
                await client.login()
            except CarLinkoAuthError:
                errors["base"] = "invalid_auth"
            except CarLinkoConnectionError as err:
                _LOGGER.warning("Could not reach CarLinko region %s: %s", entry.data[CONF_REGION], err)
                errors["base"] = "cannot_connect"
            except Exception as err:
                _LOGGER.error(
                    "Unexpected error talking to CarLinko region %s\n%s",
                    entry.data[CONF_REGION],
                    redact_traceback(err),
                )
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    entry, data={**entry.data, CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            description_placeholders={"email": entry.data[CONF_EMAIL]},
            errors=errors,
        )

    async def async_step_pick_vehicle(self, user_input: dict[str, Any] | None = None) -> Any:
        if user_input is not None:
            chosen = next(v for v in self._vehicles if v.vehicle_id == user_input[CONF_VEHICLE_ID])
            return await self._finish(chosen)

        options = {v.vehicle_id: f"{v.model} ({v.plate})" for v in self._vehicles}
        schema = vol.Schema({vol.Required(CONF_VEHICLE_ID): vol.In(options)})
        return self.async_show_form(step_id="pick_vehicle", data_schema=schema)

    async def _finish(self, vehicle: VehicleInfo) -> Any:
        await self.async_set_unique_id(vehicle.vehicle_id)
        self._abort_if_unique_id_configured()
        data: dict[str, Any] = {
            CONF_SETUP_MODE: SETUP_ACCOUNT,
            CONF_EMAIL: self._email,
            CONF_PASSWORD: self._password,
            CONF_REGION: self._region,
            CONF_VEHICLE_ID: vehicle.vehicle_id,
            CONF_DEVICE_SN: vehicle.device_sn,
            CONF_VEHICLE_MODEL: vehicle.model,
            CONF_VEHICLE_BRAND: vehicle.brand,
            CONF_VEHICLE_PLATE: vehicle.plate,
            CONF_VEHICLE_IMG_FRONT: vehicle.img_front,
            CONF_VEHICLE_IMG_SIDE: vehicle.img_side,
            CONF_VEHICLE_IMG_TOP: vehicle.img_top,
            CONF_VIN: vehicle.vin,
        }
        # Stash what the BLE transport needs; failures here are backfilled on setup.
        if self._client is not None:
            try:
                data[CONF_USER_ID] = await self._client.get_user_id()
            except CarLinkoConnectionError as err:
                _LOGGER.debug("Could not fetch userId at setup; will backfill later (%s)", err)
        address = self._discover_ble_devices().get(ble.device_name_from_sn(vehicle.device_sn))
        if address:
            data[CONF_BLE_ADDRESS] = address
        return self.async_create_entry(title="CarLinko", data=data)

    # ---- offline: no account, Bluetooth telemetry only ----

    async def async_step_offline(self, user_input: dict[str, Any] | None = None) -> Any:
        """Ask for the T-box's Bluetooth name; left empty, pick one found by a scan."""
        errors: dict[str, str] = {}
        if user_input is not None:
            text = (user_input.get(CONF_BLE_NAME) or "").strip()
            self._discovered = self._discover_ble_devices()
            if text:
                name = ble.normalize_device_name(text)
                if name is None:
                    errors[CONF_BLE_NAME] = "invalid_ble_name"
                else:
                    return await self._offline_vehicle_chosen(name, self._discovered.get(name))
            else:
                configured = self._async_current_ids()
                self._discovered = {n: a for n, a in self._discovered.items() if n not in configured}
                if not self._discovered:
                    errors["base"] = "no_devices_found"
                else:
                    return await self.async_step_offline_pick()

        schema = vol.Schema({vol.Optional(CONF_BLE_NAME): str})
        return self.async_show_form(step_id="offline", data_schema=schema, errors=errors)

    async def async_step_offline_pick(self, user_input: dict[str, Any] | None = None) -> Any:
        if user_input is not None:
            name = user_input[CONF_BLE_NAME]
            return await self._offline_vehicle_chosen(name, self._discovered.get(name))

        options = [
            SelectOptionDict(value=name, label=f"{name} ({address})")
            for name, address in sorted(self._discovered.items())
        ]
        schema = vol.Schema(
            {
                vol.Required(CONF_BLE_NAME): SelectSelector(
                    SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN)
                )
            }
        )
        return self.async_show_form(step_id="offline_pick", data_schema=schema)

    async def _offline_vehicle_chosen(self, name: str, address: str | None) -> Any:
        await self.async_set_unique_id(name)
        self._abort_if_unique_id_configured()
        self._ble_name = name
        self._ble_address = address
        return await self.async_step_offline_model()

    async def async_step_offline_model(self, user_input: dict[str, Any] | None = None) -> Any:
        """Pick the model whose capabilities the vehicle gets (there is no account to read them from)."""
        if user_input is not None:
            return self._finish_offline(user_input[CONF_MODEL])

        options = [SelectOptionDict(value=m.key, label=f"{m.brand} {m.name}") for m in MODELS.values()]
        schema = vol.Schema(
            {
                vol.Required(CONF_MODEL, default=DEFAULT_MODEL): SelectSelector(
                    SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN, translation_key="model")
                )
            }
        )
        return self.async_show_form(
            step_id="offline_model", data_schema=schema, description_placeholders={"name": self._ble_name}
        )

    def _finish_offline(self, model_key: str) -> Any:
        model = get_model(model_key)
        name = self._ble_name
        data: dict[str, Any] = {
            CONF_SETUP_MODE: SETUP_OFFLINE,
            CONF_BLE_NAME: name,
            CONF_MODEL: model.key,
            # No account: the Bluetooth name stands in for the vehicle id, and its 8 serial
            # characters for the deviceSn.
            CONF_VEHICLE_ID: name,
            CONF_DEVICE_SN: name[3:],
            CONF_VEHICLE_MODEL: model.name,
            CONF_VEHICLE_BRAND: model.brand,
            CONF_VEHICLE_PLATE: name,
        }
        if self._ble_address:
            data[CONF_BLE_ADDRESS] = self._ble_address
        # Without a VIN and userId there are no controls and no cloud: Bluetooth telemetry only.
        options = {CONF_TRANSPORT_MODE: TRANSPORT_BLE, CONF_TELEMETRY_ONLY: True}
        return self.async_create_entry(title=f"CarLinko {name}", data=data, options=options)

    def _discover_ble_devices(self) -> dict[str, str]:
        """T-boxes currently seen over BLE, by advertised name (CHR + last 8 of SN) -> address."""
        found: dict[str, str] = {}
        try:
            for info in bluetooth.async_discovered_service_info(self.hass, connectable=True):
                if ble.is_device_name(info.name):
                    found.setdefault(info.name, info.address)
        except Exception as err:  # bluetooth integration may be unavailable during the flow
            _LOGGER.debug("BLE discovery unavailable during config flow\n%s", redact_traceback(err))
        return found

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return CarLinkoOptionsFlow(config_entry)


# The visibility markers and their schema backend were introduced in HA 2026.11.
_CONDITIONAL_FIELDS = hasattr(data_entry_flow, "add_visible_conditions_to_serialized_schema")


class CarLinkoOptionsFlow(OptionsFlow):
    def __init__(self, config_entry: ConfigEntry) -> None:
        self._entry = config_entry
        self._pending_options: dict[str, Any] = {}

    @staticmethod
    def _interval_fields(values: dict[str, Any], adaptive: bool | None) -> dict:
        fields = {}
        for key, default, adaptive_field in (
            (CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL, False),
            (CONF_MIN_POLL_INTERVAL, MIN_SCAN_INTERVAL, True),
            (CONF_MAX_POLL_INTERVAL, DEFAULT_MAX_POLL_INTERVAL, True),
        ):
            if adaptive is not None and adaptive != adaptive_field:
                continue
            value = values.get(key, default)
            if adaptive is None:
                marker = data_entry_flow.Required(
                    key, default=value,
                    visible={"field": CONF_ADAPTIVE_POLLING, "value": adaptive_field},
                )
            else:
                marker = vol.Required(key, default=value)
            fields[marker] = int
        return fields

    @staticmethod
    def _polling_errors(values: dict[str, Any]) -> dict[str, str]:
        if not values.get(CONF_ADAPTIVE_POLLING, False):
            interval = values.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            if type(interval) is not int or interval < MIN_SCAN_INTERVAL:
                return {CONF_SCAN_INTERVAL: "invalid_scan_interval"}
            return {}

        minimum = values.get(CONF_MIN_POLL_INTERVAL, MIN_SCAN_INTERVAL)
        maximum = values.get(CONF_MAX_POLL_INTERVAL, DEFAULT_MAX_POLL_INTERVAL)
        if type(minimum) is not int or minimum < MIN_SCAN_INTERVAL:
            return {CONF_MIN_POLL_INTERVAL: "invalid_min_poll_interval"}
        if type(maximum) is not int or maximum < minimum:
            return {CONF_MAX_POLL_INTERVAL: "invalid_max_poll_interval"}
        return {}

    @staticmethod
    def _selected_options(user_input: dict[str, Any]) -> dict[str, Any]:
        """Keep only the submitted interval fields for the selected mode."""
        inactive_fields = (
            {CONF_SCAN_INTERVAL}
            if user_input.get(CONF_ADAPTIVE_POLLING, False)
            else {CONF_MIN_POLL_INTERVAL, CONF_MAX_POLL_INTERVAL}
        )
        return {key: value for key, value in user_input.items() if key not in inactive_fields}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Any:
        if self._entry.data.get(CONF_SETUP_MODE) == SETUP_OFFLINE:
            return await self.async_step_offline(user_input)
        return await self._async_options_form("init", user_input)

    async def async_step_offline(self, user_input: dict[str, Any] | None = None) -> Any:
        return await self._async_options_form("offline", user_input)

    async def _async_options_form(
        self, step: str, user_input: dict[str, Any] | None
    ) -> Any:
        offline = step == "offline"
        values = dict(self._entry.options)
        errors: dict[str, str] = {}
        if user_input is not None:
            values.update(self._selected_options(user_input))
            if offline:
                values[CONF_TRANSPORT_MODE] = TRANSPORT_BLE
                values[CONF_TELEMETRY_ONLY] = True
            elif values.get(CONF_WEBSOCKET) and values.get(CONF_TRANSPORT_MODE) == TRANSPORT_BLE:
                errors[CONF_WEBSOCKET] = "websocket_needs_cloud"

            if _CONDITIONAL_FIELDS:
                errors.update(self._polling_errors(values))
                if not errors:
                    return self.async_create_entry(data=values)
            elif not errors:
                self._pending_options = values
                return await self.async_step_polling()

        marker = data_entry_flow.Required if _CONDITIONAL_FIELDS else vol.Required
        schema_type = data_entry_flow.probatio.Schema if _CONDITIONAL_FIELDS else vol.Schema
        fields = {}
        if not offline:
            fields[marker(
                CONF_TRANSPORT_MODE, default=values.get(CONF_TRANSPORT_MODE, DEFAULT_TRANSPORT_MODE)
            )] = SelectSelector(
                SelectSelectorConfig(
                    options=list(TRANSPORT_MODES),
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key="transport_mode",
                )
            )
        fields[marker(
            CONF_COMBINE_WINDOWS, default=values.get(CONF_COMBINE_WINDOWS, DEFAULT_COMBINE_WINDOWS)
        )] = bool
        if not offline:
            fields[marker(
                CONF_TELEMETRY_ONLY, default=values.get(CONF_TELEMETRY_ONLY, DEFAULT_TELEMETRY_ONLY)
            )] = bool
            fields[marker(CONF_WEBSOCKET, default=values.get(CONF_WEBSOCKET, DEFAULT_WEBSOCKET))] = bool
        fields[marker(CONF_ADAPTIVE_POLLING, default=values.get(CONF_ADAPTIVE_POLLING, False))] = bool
        if _CONDITIONAL_FIELDS:
            fields.update(self._interval_fields(values, adaptive=None))

        return self.async_show_form(
            step_id=step, data_schema=schema_type(fields), errors=errors, last_step=_CONDITIONAL_FIELDS
        )

    async def async_step_polling(self, user_input: dict[str, Any] | None = None) -> Any:
        """Show the selected interval fields on HA versions without visibility rules."""
        values = dict(self._pending_options)
        adaptive = values.get(CONF_ADAPTIVE_POLLING, False)
        errors = {}
        if user_input is not None:
            values.update(self._selected_options({**user_input, CONF_ADAPTIVE_POLLING: adaptive}))
            errors = self._polling_errors(values)
            if not errors:
                return self.async_create_entry(data=values)

        return self.async_show_form(
            step_id="polling",
            data_schema=vol.Schema(self._interval_fields(values, adaptive)),
            errors=errors,
            last_step=True,
        )

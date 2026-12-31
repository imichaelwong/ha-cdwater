"""Config flow for Chengdu Water."""

from __future__ import annotations

import re

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import DEFAULT_SCAN_HOURS
from .api import CdWaterClient, CdWaterError

KH = "kh"
SCAN_INTERVAL = "scan_interval"


def _schema(defaults: dict | None = None) -> vol.Schema:
    defaults = defaults or {}
    return vol.Schema(
        {
            vol.Required(KH, default=defaults.get(KH, "")): cv.string,
            vol.Optional(CONF_NAME, default=defaults.get(CONF_NAME, "")): cv.string,
            vol.Optional(
                SCAN_INTERVAL, default=defaults.get(SCAN_INTERVAL, DEFAULT_SCAN_HOURS)
            ): vol.All(vol.Coerce(int), vol.Range(min=1, max=24)),
        }
    )


class CdWaterConfigFlow(ConfigFlow, domain="cdwater"):
    """Add a water account and log in by WeChat QR code."""

    VERSION = 1

    def __init__(self) -> None:
        self._qr: dict | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> CdWaterOptionsFlow:
        return CdWaterOptionsFlow()

    async def async_step_user(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            kh = str(user_input[KH]).strip()
            if not re.fullmatch(r"\d{9}", kh):
                errors[KH] = "invalid_kh"
            else:
                await self.async_set_unique_id(kh)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=user_input.get(CONF_NAME) or f"成都自来水 {kh}",
                    data={**user_input, KH: kh},
                )
        return self.async_show_form(
            step_id="user", data_schema=_schema(), errors=errors
        )

    async def async_step_import(self, data: dict) -> ConfigFlowResult:
        """YAML cdwater: accounts: [...] import."""
        kh = str(data[KH]).strip()
        await self.async_set_unique_id(kh)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=data.get(CONF_NAME) or f"成都自来水 {kh}", data=data
        )

    async def async_step_reauth(self, entry_data: dict) -> ConfigFlowResult:
        return await self.async_step_qr()

    async def async_step_reconfigure(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        return await self.async_step_qr()

    def _target_entry(self) -> ConfigEntry:
        if self.source == "reauth":
            return self._get_reauth_entry()
        return self._get_reconfigure_entry()

    async def async_step_qr(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._target_entry()
        if user_input is None:
            # Opening the dialog again must not show a code that already expired.
            self._qr = None
        client = CdWaterClient(async_get_clientsession(self.hass))
        try:
            if user_input is not None and self._qr is not None:
                status = await client.async_qr_status(
                    self._qr["session_id"], self._qr["polling_secret"]
                )
                state = status.get("status")
                if state == "authorized" and status.get("token") and status.get("openid"):
                    client.token, client.openid = status["token"], status["openid"]
                    if entry.data[KH] not in await client.async_bound_numbers():
                        return self.async_abort(reason="not_bound")
                    return self.async_update_reload_and_abort(
                        entry,
                        data_updates={"token": client.token, "openid": client.openid},
                    )
                if state in ("expired", "cancelled"):
                    self._qr = None
                    errors["base"] = "expired"
                else:
                    errors["base"] = "not_scanned"
            if self._qr is None:
                self._qr = await client.async_create_qr()
        except CdWaterError:
            self._qr = None
            return self.async_abort(reason="cannot_connect")
        return self.async_show_form(
            step_id="qr",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={"qr": self._qr["qr_code_url"]},
        )


class CdWaterOptionsFlow(OptionsFlow):
    """Change the refresh interval."""

    async def async_step_init(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        SCAN_INTERVAL,
                        default=self.config_entry.data.get(
                            SCAN_INTERVAL, DEFAULT_SCAN_HOURS
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=24))
                }
            ),
        )

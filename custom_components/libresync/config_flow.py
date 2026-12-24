"""Two ways in, one identity: the hub's UPnP UDN, or a newer hub's MAC address.

Discovery sees the UDN without connecting, and the manual path reads it from the
device description: on port 38400, or on the newer hubs wherever a search reply
says. A hub whose UPnP service does not answer cannot be added, and the error
says how to bring it back: restarting the hub. See `identity.py` for the newer
hubs, which do not keep their UDN.

Both paths also store the Libre module the hub reports over LSSDP, which is what
tells a newer hub, whose 7777 needs TLS, from the original one.
"""

import asyncio
from typing import Any
from urllib.parse import urlparse

import voluptuous as vol
from aiolibresync import DiscoveredDevice, async_probe, async_probe_control, async_query_lssdp
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST
from homeassistant.helpers.selector import TextSelector
from homeassistant.helpers.service_info.ssdp import (
    ATTR_UPNP_FRIENDLY_NAME,
    ATTR_UPNP_UDN,
    SsdpServiceInfo,
)

from .const import CONF_MODULE, DEFAULT_NAME, DOMAIN, TLS_MODULES
from .identity import awaits_mac, identity

STEP_USER_SCHEMA = vol.Schema({vol.Required(CONF_HOST): TextSelector()})


class LibreSyncConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add a hub by address, or accept one Home Assistant found."""

    VERSION = 1

    def __init__(self) -> None:
        self._discovered: DiscoveredDevice | None = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The address the user typed. Probed, not trusted."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST]
            device = await _async_identify(host)
            if isinstance(device, str):
                errors["base"] = device
            else:
                await self.async_set_unique_id(identity(device), raise_on_progress=False)
                self._abort_if_unique_id_configured(updates={CONF_HOST: host})
                self._abort_if_address_configured(device)
                return self.async_create_entry(
                    title=device.name or DEFAULT_NAME,
                    data=_entry_data(host, device.module),
                )
        return self.async_show_form(
            step_id="user",
            # Typed as probatio since 2026.10, which 2026.8 does not ship; a
            # voluptuous schema is still accepted.
            data_schema=STEP_USER_SCHEMA,  # type: ignore[arg-type]
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """A new address for a hub already added. It must answer as the same hub."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST]
            device = await _async_identify(host)
            if isinstance(device, str):
                errors["base"] = device
            else:
                await self.async_set_unique_id(identity(device), raise_on_progress=False)
                if awaits_mac(entry) and device.module in TLS_MODULES:
                    # Keyed on a UDN the hub has replaced since, so a mismatch
                    # says nothing. The user says it is this hub, and setup
                    # moves the entry to the MAC address, unless another entry
                    # has it already.
                    self._abort_if_unique_id_configured()
                else:
                    self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(entry, data_updates={CONF_HOST: host})
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA,  # type: ignore[arg-type]
                user_input or entry.data,
            ),
            errors=errors,
        )

    async def async_step_ssdp(self, discovery_info: SsdpServiceInfo) -> ConfigFlowResult:
        """A MediaRenderer answered a search. Confirm it is one of ours.

        The UDN arrives in the `USN` header, so a hub already added, or ignored,
        is recognised before anything is sent to it, and followed to its new
        address. A newer hub replaces its UDN, so it is recognised only after its
        LSSDP reply. The address comes from `LOCATION`, never from the description's
        `URLBase`, which on this hardware still carries an address from months
        ago.
        """
        udn = discovery_info.upnp.get(ATTR_UPNP_UDN)
        host = urlparse(discovery_info.ssdp_location or "").hostname
        if not udn or not host:
            return self.async_abort(reason="cannot_connect")

        await self.async_set_unique_id(udn)
        self._abort_if_unique_id_configured(updates={CONF_HOST: host})

        # Generous matcher, strict probe. The description says what a host
        # claims to be; the connection to 50006, which sends nothing, says what
        # it is.
        reachable, lssdp = await asyncio.gather(async_probe_control(host), async_query_lssdp(host))
        if not reachable:
            return self.async_abort(reason="cannot_connect")

        # The name comes from the description Home Assistant has already fetched.
        self._discovered = DiscoveredDevice(
            host=host,
            udn=udn,
            name=discovery_info.upnp.get(ATTR_UPNP_FRIENDLY_NAME),
            module=lssdp.module if lssdp is not None else None,
            lssdp_usn=lssdp.usn if lssdp is not None else None,
        )
        if (unique_id := identity(self._discovered)) != udn:
            await self.async_set_unique_id(unique_id)
            self._abort_if_unique_id_configured(updates={CONF_HOST: host})
        self._abort_if_address_configured(self._discovered)
        self.context["title_placeholders"] = {"name": self._discovered.name or DEFAULT_NAME}
        return await self.async_step_discovery_confirm()

    def _abort_if_address_configured(self, device: DiscoveredDevice) -> None:
        """Do not offer a newer hub again at an address that already has an entry.

        Its entry may still be keyed on an old UDN, and whether the MAC address
        it reports changes when it moves from Wi-Fi to Ethernet is not known. A
        hub silent on LSSDP may be one of them.
        """
        if device.module is None or device.module in TLS_MODULES:
            self._async_abort_entries_match({CONF_HOST: device.host})

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask before adding. A hub is a piece of the user's hi-fi, not a sensor."""
        assert self._discovered is not None
        name = self._discovered.name or DEFAULT_NAME
        if user_input is not None:
            return self.async_create_entry(
                title=name, data=_entry_data(self._discovered.host, self._discovered.module)
            )
        self._set_confirm_only()
        return self.async_show_form(
            step_id="discovery_confirm", description_placeholders={"name": name}
        )


async def _async_identify(host: str) -> DiscoveredDevice | str:
    """Probe a hub by address, returning it or the error to show."""
    device = await async_probe(host)
    if device is None:
        return "cannot_connect"
    if identity(device) is None:
        return "no_identity"
    return device


def _entry_data(host: str, module: str | None) -> dict[str, Any]:
    """The entry's data. A module the hub did not report is left out."""
    data: dict[str, Any] = {CONF_HOST: host}
    if module is not None:
        data[CONF_MODULE] = module
    return data

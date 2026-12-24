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
from aiolibresync import (
    DiscoveredDevice,
    LibreSyncClient,
    NotConnectedError,
    async_probe,
    async_probe_control,
    async_query_lssdp,
)
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import (
    SOURCE_IGNORE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import FileSelector, FileSelectorConfig, TextSelector
from homeassistant.helpers.service_info.ssdp import (
    ATTR_UPNP_FRIENDLY_NAME,
    ATTR_UPNP_UDN,
    SsdpServiceInfo,
)

from .certificate import CertificateError, build_context, parse_certificate, parse_key
from .const import (
    CONF_CLIENT_CERT,
    CONF_CLIENT_KEY,
    CONF_MODULE,
    CONNECT_TIMEOUT,
    DEFAULT_NAME,
    DOMAIN,
    TLS_MODULES,
)
from .identity import awaits_mac, identity, is_newer_hub

STEP_USER_SCHEMA = vol.Schema({vol.Required(CONF_HOST): TextSelector()})

STEP_CERTIFICATE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CLIENT_CERT): FileSelector(
            FileSelectorConfig(accept=".pem,.crt,.cer,application/x-x509-user-cert")
        ),
        vol.Required(CONF_CLIENT_KEY): FileSelector(
            FileSelectorConfig(accept=".pem,.key,application/pkcs8")
        ),
    }
)


class LibreSyncConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add a hub by address, or accept one Home Assistant found."""

    VERSION = 1

    def __init__(self) -> None:
        self._discovered: DiscoveredDevice | None = None

    @classmethod
    @callback
    def async_supports_options_flow(cls, config_entry: ConfigEntry[Any]) -> bool:
        """Only a newer hub has an option: the certificate for its port 7777.

        Home Assistant asks once and keeps the answer, perhaps before setup has
        learnt the module, so an unknown one counts as a yes. The flow itself
        turns an original hub away.
        """
        return CONF_MODULE not in config_entry.data or is_newer_hub(config_entry)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry[Any]) -> OptionsFlow:
        return LibreSyncOptionsFlow()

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
                if not self._may_be_a_known_hub(device):
                    return self.async_create_entry(
                        title=device.name or DEFAULT_NAME,
                        data=_entry_data(host, device.module),
                    )
                errors["base"] = "no_lssdp"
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
                unique_id = identity(device)
                await self.async_set_unique_id(unique_id, raise_on_progress=False)
                other = self.hass.config_entries.async_entry_for_domain_unique_id(
                    DOMAIN, unique_id or ""
                )
                # An ignored discovery gives way to the entry, at its setup.
                if other not in (None, entry) and other.source != SOURCE_IGNORE:
                    return self.async_abort(reason="already_configured")
                if entry.unique_id in (unique_id, device.udn):
                    pass
                elif is_newer_hub(entry) and device.lssdp_usn is None:
                    # Its UDN says nothing, and its LSSDP reply was lost.
                    errors["base"] = "no_lssdp"
                elif not (awaits_mac(entry) and device.module in TLS_MODULES):
                    return self.async_abort(reason="unique_id_mismatch")
                # Otherwise the entry is keyed on a UDN the hub has replaced
                # since, so a mismatch says nothing. The user says it is this
                # hub, and setup moves the entry to the MAC address.
                if not errors:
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
        if self._may_be_a_known_hub(self._discovered):
            return self.async_abort(reason="cannot_connect")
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

    def _may_be_a_known_hub(self, device: DiscoveredDevice) -> bool:
        """Whether this may be a newer hub that has an entry, at a new address.

        A hub that gave no MAC address on LSSDP shows only its UDN, and a newer
        one replaces that. Asking again settles it: a lost reply is rare.
        """
        unidentified = device.module is None or (
            device.module in TLS_MODULES and device.lssdp_usn is None
        )
        return unidentified and any(
            is_newer_hub(entry) for entry in self._async_current_entries(include_ignore=False)
        )

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask before adding. A hub is a piece of the user's hi-fi, not a sensor."""
        assert self._discovered is not None
        name = self._discovered.name or DEFAULT_NAME
        if user_input is not None:
            # The hub may have been added, or its entry moved to the MAC address
            # or here, while this was waiting for an answer. Going on would
            # replace that entry, options included. Its address stays: it may be
            # newer than the one found here.
            self._abort_if_unique_id_configured()
            self._abort_if_address_configured(self._discovered)
            if self._may_be_a_known_hub(self._discovered):
                return self.async_abort(reason="already_configured")
            return self.async_create_entry(
                title=name, data=_entry_data(self._discovered.host, self._discovered.module)
            )
        self._set_confirm_only()
        return self.async_show_form(
            step_id="discovery_confirm", description_placeholders={"name": name}
        )


class LibreSyncOptionsFlow(OptionsFlowWithReload):
    """The owner's client certificate for a newer hub: upload, replace, remove."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if not is_newer_hub(self.config_entry):
            return self.async_abort(reason="no_certificate_needed")
        if CONF_CLIENT_CERT in self.config_entry.options:
            return self.async_show_menu(
                step_id="init", menu_options=["certificate", "remove_certificate"]
            )
        return await self.async_step_certificate()

    async def async_step_certificate(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Saved only once the hub has opened port 7777 to it."""
        errors: dict[str, str] = {}
        if user_input is not None:
            options, errors = await self._async_check(user_input)
            if not errors:
                if options == self.config_entry.options:
                    # Not a change, so nothing would reload. The check opened a
                    # second session from this address, which can cost the
                    # running one its pushes, and a failed setup can go on now.
                    self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
                return self.async_create_entry(data=options)
        # An upload is gone once read, so after an error both are asked again.
        return self.async_show_form(
            step_id="certificate",
            data_schema=STEP_CERTIFICATE_SCHEMA,  # type: ignore[arg-type]
            errors=errors,
        )

    async def async_step_remove_certificate(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Asked first: the uploaded key is not kept anywhere else."""
        if user_input is not None:
            return self.async_create_entry(data={})
        return self.async_show_form(step_id="remove_certificate")

    async def _async_check(
        self, user_input: dict[str, Any]
    ) -> tuple[dict[str, str], dict[str, str]]:
        """The options to save, or the errors to show."""
        certificate, key = await self.hass.async_add_executor_job(
            _read_uploads, self.hass, user_input[CONF_CLIENT_CERT], user_input[CONF_CLIENT_KEY]
        )
        options: dict[str, str] = {}
        errors: dict[str, str] = {}
        for field, parse, data in (
            (CONF_CLIENT_CERT, parse_certificate, certificate),
            (CONF_CLIENT_KEY, parse_key, key),
        ):
            try:
                options[field] = await self.hass.async_add_executor_job(parse, data)
            except CertificateError as err:
                errors[field] = err.reason
        if errors:
            return {}, errors
        try:
            context = await self.hass.async_add_executor_job(build_context, options)
        except CertificateError as err:
            return {}, {"base": err.reason}

        host = self.config_entry.data[CONF_HOST]
        client = LibreSyncClient(
            host, media_ssl=context, module=self.config_entry.data.get(CONF_MODULE)
        )
        try:
            await client.async_connect(timeout=CONNECT_TIMEOUT)
        except NotConnectedError:
            # The other port tells a refused certificate from a hub that is off.
            refused = await async_probe_control(host)
            return {}, {"base": "certificate_refused" if refused else "cannot_connect"}
        await client.async_disconnect()
        return options, {}


def _read_uploads(hass: HomeAssistant, *file_ids: str) -> list[bytes]:
    """The uploaded files, removed as they are read. One that is gone is empty."""
    contents = []
    for file_id in file_ids:
        try:
            with process_uploaded_file(hass, file_id) as path:
                contents.append(path.read_bytes())
        except ValueError:
            contents.append(b"")
    return contents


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

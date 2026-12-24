"""The LibreSync integration: one client per config entry, shared by every entity.

No `DataUpdateCoordinator`. Both protocols push — volume, source, transport and
metadata all arrive as events — so the client owns the state and entities
subscribe to it. A coordinator polling every thirty seconds would give a UI that
is permanently late on a device that notifies within a second. The library keeps
a slow poll of its own for the two properties nothing announces, and that is a
safety net rather than the mechanism.
"""

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from aiolibresync import (
    POLL_INTERVAL,
    DeviceState,
    LibreSyncClient,
    NotConnectedError,
    async_probe_control,
    async_query_lssdp,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .certificate import CertificateError, build_context
from .const import (
    CONF_CLIENT_CERT,
    CONF_MODULE,
    CONNECT_TIMEOUT,
    DOMAIN,
    MANUFACTURER,
    PLATFORMS,
    TLS_MODULES,
    TLS_POLL_INTERVAL,
)
from .identity import (
    async_adopt_mac,
    async_move_registries,
    awaits_mac,
    is_mac,
    is_newer_hub,
    ran_in_plaintext,
)

_LOGGER = logging.getLogger(__name__)

type LibreSyncConfigEntry = ConfigEntry[LibreSyncClient]


async def async_setup_entry(hass: HomeAssistant, entry: LibreSyncConfigEntry) -> bool:
    """Connect to the hub, wait until both ports answer, and hand over the client.

    A hub that does not answer in time is `ConfigEntryNotReady`: Home Assistant
    retries in the background, and nothing else waits on it. The library
    disconnects again before raising, so a retry leaves no client behind. Once
    set up, a later disconnection is not a setup failure: the entities go
    unavailable and the client reconnects on its own.
    """
    # A newer hub, whose 7777 needs a certificate, runs on 50006 alone unless its
    # owner supplied one, and its power is polled more often either way.
    # An entry without the module, from before 0.3 or added while the LSSDP
    # reply was lost, asks again: on an LS10 hub the 7777 attempt below fails
    # and the retry asks once more, so a lost reply corrects itself. A newer
    # hub's entry from before 0.3.0b5 is keyed on a UDN the hub replaces: the
    # same reply carries the identity to move it to.
    if CONF_MODULE not in entry.data or awaits_mac(entry):
        lssdp = await async_query_lssdp(entry.data[CONF_HOST])
        if lssdp is not None:
            if lssdp.module in TLS_MODULES and ran_in_plaintext(hass, entry):
                # A newer hub took over the address of an original one. Retried
                # until discovery or the user gives the entry its new address.
                raise ConfigEntryNotReady(
                    translation_domain=DOMAIN,
                    translation_key="another_hub",
                    translation_placeholders={"host": entry.data[CONF_HOST]},
                )
            if CONF_MODULE not in entry.data and lssdp.module is not None:
                hass.config_entries.async_update_entry(
                    entry, data={**entry.data, CONF_MODULE: lssdp.module}
                )
            await async_adopt_mac(hass, entry, lssdp)
    if entry.unique_id is not None and is_mac(entry.unique_id):
        async_move_registries(hass, entry, entry.unique_id)
    host = entry.data[CONF_HOST]
    newer = is_newer_hub(entry)
    context = None
    if newer and CONF_CLIENT_CERT in entry.options:
        try:
            context = await hass.async_add_executor_job(build_context, entry.options)
        except CertificateError as err:
            raise ConfigEntryError(
                translation_domain=DOMAIN, translation_key="unusable_certificate"
            ) from err
    client = LibreSyncClient(
        host,
        media=not newer or context is not None,
        media_ssl=context,
        module=entry.data.get(CONF_MODULE),
        poll_interval=TLS_POLL_INTERVAL if newer else POLL_INTERVAL,
    )
    try:
        await client.async_connect(timeout=CONNECT_TIMEOUT)
    except NotConnectedError as err:
        # With 50006 answering, what is left is 7777: a hub that stopped
        # accepting the certificate, or one still booting. Retried, since the
        # two look the same from here.
        refused = context is not None and await async_probe_control(host)
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="certificate_refused" if refused else "cannot_connect",
            translation_placeholders={"host": host},
        ) from err

    # Through the entry rather than in `async_unload_entry`: Home Assistant runs
    # these after the platforms have unloaded.
    entry.async_on_unload(client.async_disconnect)
    entry.runtime_data = client

    # The model answers a moment after the ports come up, and Home Assistant
    # reads `device_info` only when an entity is added. So the device is created
    # here, and kept current from the pushed state, before and after the
    # entities register. The hub's serial is a production code of the Libre
    # module, not the serial printed on the product, so the card does not carry
    # it; versions up to 0.2.1 put it there, and this clears it.
    if TYPE_CHECKING:
        assert entry.unique_id is not None  # the config flow refuses an entry without one
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.unique_id)},
        manufacturer=MANUFACTURER,
        name=entry.title,
    )
    if device.serial_number is not None:
        dr.async_get(hass).async_update_device(device.id, serial_number=None)
    update_device = _device_updater(hass, device.id)
    entry.async_on_unload(client.subscribe(update_device))
    update_device(client.state)
    unsubscribe_logger = client.subscribe(
        _availability_logger(entry.data[CONF_HOST], client.state.available)
    )
    entry.async_on_unload(unsubscribe_logger)

    @callback
    def stop_logging(_event: Event) -> None:
        """Stop logging: the connections close as Home Assistant stops."""
        unsubscribe_logger()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop_logging))

    # The audio binary sensor of 0.2.x is gone: drop its registry entry, which
    # would otherwise stay behind as an orphan.
    registry = er.async_get(hass)
    if audio := registry.async_get_entity_id(
        Platform.BINARY_SENSOR, DOMAIN, f"{entry.unique_id}_audio"
    ):
        registry.async_remove(audio)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


def _device_updater(hass: HomeAssistant, device_id: str) -> Callable[[DeviceState], None]:
    """Keep the model on the device card current."""
    seen: str | None = None

    @callback
    def update(state: DeviceState) -> None:
        nonlocal seen
        # Called on every push, including the position once a second.
        if not state.model or state.model == seen:
            return
        seen = state.model
        dr.async_get(hass).async_update_device(device_id, model=state.model)

    return update


def _availability_logger(host: str, available: bool) -> Callable[[DeviceState], None]:
    """Log once when the hub becomes unavailable and once when it is back.

    Here rather than in the entities, which would each log the same drop. The
    client reconnects for ever without logging above debug, so this is the only
    trace of an outage at the default level.
    """

    @callback
    def log(state: DeviceState) -> None:
        nonlocal available
        if state.available == available:
            return
        available = state.available
        if available:
            _LOGGER.info("The hub at %s is back online", host)
        else:
            _LOGGER.info("The hub at %s is unavailable", host)

    return log


async def async_unload_entry(hass: HomeAssistant, entry: LibreSyncConfigEntry) -> bool:
    """Unload the platforms. The client disconnects afterwards, through the entry.

    In that order: an entity whose callback fired against a half-closed client
    would log an exception in the middle of a perfectly ordinary reload.
    """
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

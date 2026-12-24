"""What a hub is recognised by: its UDN, or on the newer hubs its MAC address.

The UDN of the original Stereo Hub does not change. A Stereo Hub HT replaces
its own, across a mains cut at least, so an entry keyed on it stops matching the
hub. Those hubs are keyed on the `USN` of their LSSDP reply instead, which is a
MAC address: the Wi-Fi one, on the Stereo Hub HT it was compared on.
"""

import logging
import re
from typing import Any

from aiolibresync import DiscoveredDevice, LssdpInfo
from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import CONF_MODULE, DOMAIN, TLS_MODULES

_LOGGER = logging.getLogger(__name__)

_MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}")


def is_mac(unique_id: str | None) -> bool:
    """Whether an entry is keyed on a MAC address rather than on a UDN."""
    return unique_id is not None and _MAC.fullmatch(unique_id) is not None


def mac_identity(module: str | None, usn: str | None) -> str | None:
    """The MAC address that identifies a newer hub, or None to use the UDN."""
    if module not in TLS_MODULES or usn is None:
        return None
    return dr.format_mac(usn)


def identity(device: DiscoveredDevice) -> str | None:
    """What to key an entry on, or None for a hub that will not say who it is.

    A newer hub whose LSSDP reply was lost is keyed on its UDN for now: setup
    asks again and moves the entry to the MAC address.
    """
    return mac_identity(device.module, device.lssdp_usn) or device.udn or None


def is_newer_hub(entry: ConfigEntry[Any]) -> bool:
    """Whether the entry's hub is built on a module whose 7777 needs TLS."""
    return entry.data.get(CONF_MODULE) in TLS_MODULES


def awaits_mac(entry: ConfigEntry[Any]) -> bool:
    """Whether this is a newer hub's entry still keyed on a UDN."""
    return is_newer_hub(entry) and not is_mac(entry.unique_id)


async def async_adopt_mac(hass: HomeAssistant, entry: ConfigEntry[Any], info: LssdpInfo) -> None:
    """Move a newer hub's entry from its UDN to its MAC address.

    The entities and the device move with it, so their names, areas and history
    stay. An entry already on a MAC address is never moved: a hub that reports
    another one may be another hub that took over the address.

    The move itself trusts the address, since the old UDN can no longer be
    checked. With two newer hubs that swapped addresses before it, the entry
    takes the other one's MAC address and keeps it: remove it and add it again.
    """
    old = entry.unique_id
    new = mac_identity(info.module, info.usn)
    if new is None or old is None or is_mac(old):
        return
    other = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, new)
    if other is not None:
        if other.source != SOURCE_IGNORE:
            _LOGGER.warning(
                "%s and %s are the same hub, added twice because it changed its identity; "
                "remove one of them",
                entry.title,
                other.title,
            )
            return
        # An ignored discovery of this very hub, as when one is added by hand.
        await hass.config_entries.async_remove(other.entry_id)

    async_move_registries(hass, entry, new)
    hass.config_entries.async_update_entry(entry, unique_id=new)


@callback
def async_move_registries(hass: HomeAssistant, entry: ConfigEntry[Any], new: str) -> None:
    """Key the entry's entities and device on `new`, whatever they are keyed on.

    Also called at every setup of an entry already on its MAC address. Home
    Assistant writes its entries to disk seconds after a change, and these two
    registries up to three minutes after: a power cut in between would leave
    them on the UDN, and setup would then create everything anew next to them.
    """
    entities = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(entities, entry.entry_id):
        # `<base>` for the media player, `<base>_<key>` for the others. Neither
        # a UDN nor a MAC address holds an underscore.
        base, separator, key = entity.unique_id.partition("_")
        unique_id = f"{new}{separator}{key}"
        if base != new and not entities.async_get_entity_id(entity.domain, DOMAIN, unique_id):
            entities.async_update_entity(entity.entity_id, new_unique_id=unique_id)
    devices = dr.async_get(hass)
    own = dr.async_entries_for_config_entry(devices, entry.entry_id)
    if any((DOMAIN, new) in device.identifiers for device in own):
        return  # done, or a setup before this check has made a second device
    for device in own:
        if any(domain == DOMAIN for domain, _ in device.identifiers):
            devices.async_update_device(device.id, new_identifiers={(DOMAIN, new)})


def ran_in_plaintext(hass: HomeAssistant, entry: ConfigEntry[Any]) -> bool:
    """Whether the entry's hub has ever answered on 7777 without a certificate.

    Its model comes from there and stays on the device, so an entry that has one
    and no known module belongs to an original hub, whoever answers at its
    address now.
    """
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return CONF_MODULE not in entry.data and any(device.model for device in devices)

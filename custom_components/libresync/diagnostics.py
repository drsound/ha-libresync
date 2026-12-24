"""What a stranger sends when their hub misbehaves.

Phase 5 of this project is beta testers on hardware nobody here owns, and this
is the only thing that makes their bug reports actionable. It ships in the first
release for that reason rather than being bolted on later.

The library assembles most of it — the state, the frames it could not decode,
the declared model — with the track metadata already redacted. This adds the
config entry and hides the address.
"""

from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant

from . import LibreSyncConfigEntry
from .const import CONF_CLIENT_CERT
from .identity import is_mac

TO_REDACT = {CONF_HOST}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: LibreSyncConfigEntry
) -> dict[str, Any]:
    client = getattr(entry, "runtime_data", None)
    return {
        "entry": {
            "title": entry.title,
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            # The options hold a private key: only whether they do.
            "client_certificate": CONF_CLIENT_CERT in entry.options,
            # The UDN stays: it is the entry's identity, and its node part is
            # random, not the hub's MAC. The library redacts its own part. A
            # newer hub is keyed on its MAC address, which does not stay.
            "unique_id": REDACTED if is_mac(entry.unique_id) else entry.unique_id,
        },
        # A setup that failed left no client, and is worth a report too.
        "client": client.diagnostics() if client is not None else None,
    }

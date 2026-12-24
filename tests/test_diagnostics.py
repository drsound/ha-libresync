"""The dump that has to be enough to debug a hub nobody here owns."""

from unittest.mock import patch

from aiolibresync import NotConnectedError
from homeassistant.const import CONF_HOST
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)

from .test_media_player import setup


async def test_diagnostics_carry_the_state_and_hide_the_address(
    hass, config_entry, mock_client, hass_client
):
    await setup(hass, config_entry, mock_client)
    result = await get_diagnostics_for_config_entry(hass, hass_client, config_entry)

    assert "client" in result
    assert result["entry"]["data"][CONF_HOST] == "**REDACTED**"
    # The UDN stays: it is the entry's identity, and its node part is random,
    # not the hub's MAC.
    assert result["entry"]["unique_id"].startswith("uuid:")


async def test_diagnostics_of_a_setup_that_failed_can_be_downloaded(
    hass, config_entry, mock_client, hass_client
):
    mock_client.async_connect.side_effect = NotConnectedError("no answer")
    config_entry.add_to_hass(hass)
    with patch("custom_components.libresync.LibreSyncClient", return_value=mock_client):
        await hass.config_entries.async_setup(config_entry.entry_id)
    result = await get_diagnostics_for_config_entry(hass, hass_client, config_entry)
    assert result["client"] is None
    assert result["entry"]["title"] == config_entry.title

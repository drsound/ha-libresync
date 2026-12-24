"""Newer hubs are recognised by the MAC address in their LSSDP reply.

A Stereo Hub HT replaces its UDN, and an entry added before 0.3.0b5 is keyed on
one the hub no longer reports.
"""

from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
from aiolibresync import LssdpInfo
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service_info.ssdp import SsdpServiceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.libresync.const import CONF_MODULE, DOMAIN
from custom_components.libresync.diagnostics import async_get_config_entry_diagnostics

from .conftest import FOUND, HOST, UDN

OLD_UDN = "uuid:11111111-2222-4333-8444-555555555555"
NEW_UDN = "uuid:66666666-7777-4888-9999-aaaaaaaaaaaa"
USN = "0123456789AB"
MAC = "01:23:45:67:89:ab"
OTHER_USN = "0123456789AC"
OTHER_MAC = "01:23:45:67:89:ac"
NEW_HOST = "192.168.10.99"

LS10 = LssdpInfo(module="LS10", usn=USN)
HT = replace(FOUND, udn=NEW_UDN, module="LS10", lssdp_usn=USN)


def _entry(unique_id=OLD_UDN, host=HOST, **kwargs) -> MockConfigEntry:
    data = {CONF_HOST: host, CONF_MODULE: "LS10"}
    return MockConfigEntry(
        domain=DOMAIN, title="Stereo Hub", unique_id=unique_id, data=data, **kwargs
    )


async def _setup(hass, entry, mock_client) -> None:
    mock_client.media = False
    mock_client.module = "LS10"
    if hass.config_entries.async_get_entry(entry.entry_id) is None:
        entry.add_to_hass(hass)
    with patch("custom_components.libresync.LibreSyncClient", return_value=mock_client):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


# --- an entry that already exists ---------------------------------------------


async def test_an_entry_on_a_udn_moves_to_the_mac_with_its_entities_and_device(
    hass, mock_client, mock_lssdp
):
    # As 0.3.0b4 left it: set up on the UDN, renamed by the user since.
    entry = _entry()
    await _setup(hass, entry, mock_client)
    entities, devices = er.async_get(hass), dr.async_get(hass)
    entities.async_update_entity(
        "media_player.stereo_hub", new_entity_id="media_player.living_room"
    )
    [device] = dr.async_entries_for_config_entry(devices, entry.entry_id)
    devices.async_update_device(device.id, name_by_user="Living room")
    assert await hass.config_entries.async_unload(entry.entry_id)

    mock_lssdp.return_value = LS10
    await _setup(hass, entry, mock_client)

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == MAC
    assert {
        e.entity_id: e.unique_id
        for e in er.async_entries_for_config_entry(entities, entry.entry_id)
    } == {
        "media_player.living_room": MAC,
        "switch.stereo_hub_power": f"{MAC}_power",
        "switch.stereo_hub_room_correction": f"{MAC}_room_correction",
    }
    [moved] = dr.async_entries_for_config_entry(devices, entry.entry_id)
    assert (moved.id, moved.name_by_user) == (device.id, "Living room")
    assert moved.identifiers == {(DOMAIN, MAC)}


async def test_a_moved_entry_does_not_ask_again(hass, mock_client, mock_lssdp):
    await _setup(hass, _entry(MAC), mock_client)
    mock_lssdp.assert_not_awaited()


@pytest.mark.parametrize(
    "info",
    [
        pytest.param(None, id="silent"),
        pytest.param(LssdpInfo(module="LS10"), id="no_usn"),
        # The address now belongs to an original hub, which is not this one.
        pytest.param(LssdpInfo(module="LS9", usn=USN), id="ls9"),
    ],
)
async def test_an_entry_stays_on_its_udn_until_the_hub_gives_a_mac(
    hass, mock_client, mock_lssdp, info
):
    """It still loads, since it connects by address."""
    mock_lssdp.return_value = info
    entry = _entry()
    await _setup(hass, entry, mock_client)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == OLD_UDN


async def test_an_entry_that_never_learned_its_module_moves_in_the_same_setup(
    hass, mock_client, mock_lssdp
):
    mock_lssdp.return_value = LS10
    entry = MockConfigEntry(domain=DOMAIN, unique_id=OLD_UDN, data={CONF_HOST: HOST})
    await _setup(hass, entry, mock_client)
    assert entry.unique_id == MAC
    assert entry.data[CONF_MODULE] == "LS10"
    mock_lssdp.assert_awaited_once()


async def test_an_original_hub_keeps_its_udn(hass, mock_client, mock_lssdp):
    mock_lssdp.return_value = LssdpInfo(module="LS9", usn=USN)
    entry = MockConfigEntry(domain=DOMAIN, unique_id=UDN, data={CONF_HOST: HOST})
    await _setup(hass, entry, mock_client)
    assert entry.unique_id == UDN


async def test_a_hub_added_twice_is_reported_and_neither_entry_is_lost(
    hass, mock_client, mock_lssdp, caplog
):
    mock_lssdp.return_value = LS10
    first, second = _entry(MAC), _entry(OLD_UDN)
    first.add_to_hass(hass)
    await _setup(hass, second, mock_client)
    assert (first.unique_id, second.unique_id) == (MAC, OLD_UDN)
    assert second.state is ConfigEntryState.LOADED
    assert "added twice" in caplog.text


async def test_an_ignored_discovery_of_the_hub_gives_way_to_its_entry(
    hass, mock_client, mock_lssdp
):
    mock_lssdp.return_value = LS10
    MockConfigEntry(domain=DOMAIN, source="ignore", unique_id=MAC).add_to_hass(hass)
    entry = _entry()
    await _setup(hass, entry, mock_client)
    assert entry.unique_id == MAC
    assert hass.config_entries.async_entries(DOMAIN) == [entry]


async def test_diagnostics_hide_the_mac_and_keep_a_udn(hass, mock_client):
    """The file is posted on public issues."""
    entry = _entry(MAC)
    await _setup(hass, entry, mock_client)
    dump = await async_get_config_entry_diagnostics(hass, entry)
    assert MAC not in str(dump)


async def test_registries_left_behind_by_a_crash_follow_at_the_next_setup(hass, mock_client):
    """The entry reaches the disk minutes before the registries do."""
    entry = _entry()
    await _setup(hass, entry, mock_client)
    registry = er.async_get(hass)
    before = {e.entity_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.config_entries.async_update_entry(entry, unique_id=MAC)

    await _setup(hass, entry, mock_client)
    after = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert {e.entity_id for e in after} == before
    assert all(e.unique_id.startswith(MAC) for e in after)
    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.identifiers == {(DOMAIN, MAC)}


async def test_a_second_device_made_after_a_crash_does_not_stop_setup(hass, mock_client):
    """0.3.0b5 did not look for registries left behind, and made new ones."""
    entry = _entry(MAC)
    entry.add_to_hass(hass)
    for base in (OLD_UDN, MAC):
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, base)}
        )
        er.async_get(hass).async_get_or_create("media_player", DOMAIN, base, config_entry=entry)
    await _setup(hass, entry, mock_client)
    assert entry.state is ConfigEntryState.LOADED


async def test_an_original_hub_does_not_become_the_newer_one_at_its_old_address(
    hass, mock_client, mock_lssdp
):
    """An entry from before 0.3 never stored its module, but its hub has given
    its model over a plaintext 7777."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=UDN, data={CONF_HOST: HOST})
    entry.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, UDN)}, model="Stereo Hub"
    )
    mock_lssdp.return_value = LS10
    await _setup(hass, entry, mock_client)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert "Another hub" in entry.reason
    assert (entry.unique_id, dict(entry.data)) == (UDN, {CONF_HOST: HOST})


# --- the config flow -----------------------------------------------------------


@pytest.fixture
def no_setup():
    with patch("custom_components.libresync.async_setup_entry", return_value=True):
        yield


@pytest.fixture
def probe(no_setup):
    """The manual path's probe and discovery's port check, both finding an HT."""
    found = AsyncMock(return_value=HT)
    with (
        patch("custom_components.libresync.config_flow.async_probe", found),
        patch(
            "custom_components.libresync.config_flow.async_probe_control",
            AsyncMock(return_value=True),
        ),
    ):
        yield found


async def _add_by_hand(hass, host=HOST):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    return await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: host})


async def _discover(hass, udn=NEW_UDN, host=HOST):
    info = SsdpServiceInfo(
        ssdp_usn=f"{udn}::urn:schemas-upnp-org:device:MediaRenderer:1",
        ssdp_st="urn:schemas-upnp-org:device:MediaRenderer:1",
        ssdp_location=f"http://{host}:49494/description.xml",
        upnp={"UDN": udn, "manufacturer": "Platin", "friendlyName": "Stereo"},
    )
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": "ssdp"}, data=info)


async def test_a_newer_hub_added_by_hand_is_keyed_on_its_mac(hass, probe):
    result = await _add_by_hand(hass)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == MAC


async def test_a_newer_hub_whose_upnp_service_is_down_can_be_added(hass, probe):
    probe.return_value = replace(HT, udn=None)
    result = await _add_by_hand(hass)
    assert result["result"].unique_id == MAC


async def test_a_newer_hub_without_a_usn_is_keyed_on_its_udn_for_now(hass, probe):
    probe.return_value = replace(HT, lssdp_usn=None)
    result = await _add_by_hand(hass)
    assert result["result"].unique_id == NEW_UDN


async def test_a_discovered_newer_hub_is_keyed_on_its_mac(hass, probe, mock_lssdp):
    mock_lssdp.return_value = LS10
    result = await _discover(hass)
    assert result["step_id"] == "discovery_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["result"].unique_id == MAC
    assert result["data"] == {CONF_HOST: HOST, CONF_MODULE: "LS10"}


async def test_a_new_udn_and_address_do_not_make_a_new_hub(hass, probe, mock_lssdp):
    """After a mains cut the hub comes back with another UDN, here at another
    address too. The entry follows it."""
    mock_lssdp.return_value = LS10
    entry = _entry(MAC)
    entry.add_to_hass(hass)
    result = await _discover(hass, host=NEW_HOST)
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == NEW_HOST


async def test_two_discoveries_of_one_hub_under_two_udns_are_one(hass, probe, mock_lssdp):
    mock_lssdp.return_value = LS10
    assert (await _discover(hass, udn=OLD_UDN))["type"] is FlowResultType.FORM
    assert (await _discover(hass, udn=NEW_UDN))["reason"] == "already_in_progress"


@pytest.mark.parametrize("unique_id", [OLD_UDN, OTHER_MAC], ids=["old_udn", "other_mac"])
@pytest.mark.parametrize("info", [LS10, None], ids=["answers", "silent"])
async def test_a_hub_already_added_at_the_address_is_not_offered_again(
    hass, probe, mock_lssdp, unique_id, info
):
    """Whatever its entry is keyed on: a UDN it has replaced, or a MAC address
    that is no longer the one it reports, if plugging in Ethernet changes it."""
    mock_lssdp.return_value = info
    entry = _entry(unique_id)
    entry.add_to_hass(hass)
    assert (await _discover(hass))["reason"] == "already_configured"
    assert entry.unique_id == unique_id


async def test_a_second_newer_hub_can_be_added(hass, probe, mock_lssdp):
    _entry(OTHER_MAC, host=NEW_HOST).add_to_hass(hass)
    mock_lssdp.return_value = LS10
    assert (await _discover(hass))["step_id"] == "discovery_confirm"
    assert (await _add_by_hand(hass))["type"] is FlowResultType.CREATE_ENTRY


async def _reconfigure(hass, entry, host=NEW_HOST):
    result = await entry.start_reconfigure_flow(hass)
    return await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: host})


async def test_a_new_address_is_accepted_for_an_entry_on_a_replaced_udn(hass, probe):
    """The UDN cannot match any more, so a mismatch proves nothing."""
    entry = _entry(OLD_UDN)
    entry.add_to_hass(hass)
    result = await _reconfigure(hass, entry)
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == NEW_HOST


async def test_a_new_address_of_a_hub_with_its_own_entry_is_refused(hass, probe):
    entry = _entry(OLD_UDN)
    entry.add_to_hass(hass)
    _entry(MAC, host=NEW_HOST).add_to_hass(hass)
    assert (await _reconfigure(hass, entry))["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == HOST


async def test_a_new_address_with_another_mac_is_refused(hass, probe):
    entry = _entry(OTHER_MAC)
    entry.add_to_hass(hass)
    assert (await _reconfigure(hass, entry))["reason"] == "unique_id_mismatch"
    assert entry.data[CONF_HOST] == HOST


@pytest.mark.parametrize("module", ["LS10", None], ids=["known", "unknown"])
@pytest.mark.parametrize("usn", [USN, None], ids=["usn", "no_usn"])
async def test_a_new_address_that_still_shows_the_same_udn_is_accepted(hass, probe, module, usn):
    data = {CONF_HOST: HOST} | ({CONF_MODULE: module} if module else {})
    entry = MockConfigEntry(domain=DOMAIN, unique_id=NEW_UDN, data=data)
    entry.add_to_hass(hass)
    probe.return_value = replace(HT, lssdp_usn=usn)
    assert (await _reconfigure(hass, entry))["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == NEW_HOST


async def test_a_new_address_is_accepted_over_an_ignored_discovery(hass, probe):
    MockConfigEntry(domain=DOMAIN, source="ignore", unique_id=MAC).add_to_hass(hass)
    entry = _entry(OLD_UDN)
    entry.add_to_hass(hass)
    assert (await _reconfigure(hass, entry))["reason"] == "reconfigure_successful"


SILENT = replace(HT, module=None, lssdp_usn=None)


@pytest.mark.parametrize("unique_id", [MAC, OLD_UDN])
async def test_a_lost_reply_at_a_new_address_is_not_called_another_hub(hass, probe, unique_id):
    entry = _entry(unique_id)
    entry.add_to_hass(hass)
    probe.return_value = SILENT
    result = await _reconfigure(hass, entry)
    assert result["errors"] == {"base": "no_lssdp"}
    probe.return_value = HT
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: NEW_HOST}
    )
    assert result["reason"] == "reconfigure_successful"


async def test_a_lost_reply_does_not_add_a_known_hub_again(hass, probe, mock_lssdp):
    mock_lssdp.return_value = None
    probe.return_value = replace(SILENT, host=NEW_HOST)
    _entry(MAC).add_to_hass(hass)
    assert (await _add_by_hand(hass, NEW_HOST))["errors"] == {"base": "no_lssdp"}
    # Under yet another UDN, or the form left open above would answer first.
    assert (await _discover(hass, udn=OLD_UDN, host=NEW_HOST))["reason"] == "cannot_connect"


async def test_a_newer_hub_without_its_mac_is_not_added_next_to_a_known_one(
    hass, probe, mock_lssdp
):
    mock_lssdp.return_value = LssdpInfo(module="LS10")
    probe.return_value = replace(HT, host=NEW_HOST, lssdp_usn=None)
    _entry(MAC).add_to_hass(hass)
    assert (await _add_by_hand(hass, NEW_HOST))["errors"] == {"base": "no_lssdp"}
    assert (await _discover(hass, udn=OLD_UDN, host=NEW_HOST))["reason"] == "cannot_connect"


async def test_an_unidentified_discovery_left_waiting_does_not_add_a_known_hub(
    hass, probe, mock_lssdp
):
    mock_lssdp.return_value = None
    card = await _discover(hass, host=NEW_HOST)
    assert card["step_id"] == "discovery_confirm"
    entry = _entry(MAC)
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_configure(card["flow_id"], {})
    assert result["reason"] == "already_configured"
    assert hass.config_entries.async_entries(DOMAIN) == [entry]


async def test_the_same_udn_does_not_hide_another_entry_for_the_hub(hass, probe):
    entry = _entry(NEW_UDN)
    entry.add_to_hass(hass)
    _entry(MAC, host=NEW_HOST).add_to_hass(hass)
    assert (await _reconfigure(hass, entry))["reason"] == "already_configured"


@pytest.mark.parametrize("address", [NEW_HOST, "192.168.10.77"])
async def test_a_discovery_left_waiting_does_not_replace_the_entry(
    hass, probe, mock_lssdp, address
):
    """The entry was given the hub's new address meanwhile, and moved to its
    MAC address. Accepting the old card would drop its options, or take it back
    to the address the hub had when it was found."""
    mock_lssdp.return_value = LS10
    entry = _entry(OLD_UDN, options={"client_cert": "x", "client_key": "y"})
    entry.add_to_hass(hass)
    card = await _discover(hass, host=NEW_HOST)
    assert card["step_id"] == "discovery_confirm"
    hass.config_entries.async_update_entry(
        entry, unique_id=MAC, data={**entry.data, CONF_HOST: address}
    )
    result = await hass.config_entries.flow.async_configure(card["flow_id"], {})
    assert result["reason"] == "already_configured"
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.options["client_cert"] == "x"
    assert entry.data[CONF_HOST] == address

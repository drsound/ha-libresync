"""The player, and the two things about it that are easy to get wrong."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from aiolibresync import PlayState, Source
from homeassistant.components.media_player import MediaPlayerState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.exceptions import ServiceValidationError

from .conftest import FULL_STATE, push

ENTITY = "media_player.stereo_hub"


async def setup(hass, config_entry, mock_client):
    """Load the entry with a client that never opens a socket."""
    config_entry.add_to_hass(hass)
    with patch("custom_components.libresync.LibreSyncClient", return_value=mock_client):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()


async def test_state_comes_from_the_audio_and_not_the_transport(hass, config_entry, mock_client):
    """A physical input with nothing plugged in: 7777 says PLAYING for ever.

    Measured 2026-08-16 over five USB selections, and seen again on the hub the
    same evening with the power switched *off*. The entity believes byte 8.
    """
    await setup(hass, config_entry, mock_client)
    push(mock_client, FULL_STATE.evolve(play_state=PlayState.PLAYING, audio_state=PlayState.IDLE))
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == MediaPlayerState.IDLE


async def test_loading_is_buffering(hass, config_entry, mock_client):
    await setup(hass, config_entry, mock_client)
    push(mock_client, FULL_STATE.evolve(audio_state=PlayState.LOADING))
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == MediaPlayerState.BUFFERING


async def test_a_disconnected_hub_is_unavailable(hass, config_entry, mock_client):
    await setup(hass, config_entry, mock_client)
    push(mock_client, FULL_STATE.evolve(available=False))
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == STATE_UNAVAILABLE


async def test_a_powered_down_hub_is_not_unavailable(hass, config_entry, mock_client):
    """Port 7777 answers while the hub is switched off, so `unavailable` would
    be a lie. Only the socket decides that one."""
    await setup(hass, config_entry, mock_client)
    push(mock_client, FULL_STATE.evolve(power=False, audio_state=PlayState.IDLE))
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == MediaPlayerState.IDLE


async def test_the_player_offers_no_on_or_off(hass, config_entry, mock_client):
    """Power is a switch. A media player carrying it would say off while music
    played, because on the wake path power arrives last."""
    from homeassistant.components.media_player import MediaPlayerEntityFeature

    await setup(hass, config_entry, mock_client)
    features = hass.states.get(ENTITY).attributes["supported_features"]
    assert not features & MediaPlayerEntityFeature.TURN_ON
    assert not features & MediaPlayerEntityFeature.TURN_OFF


async def test_the_source_list_is_the_devices_own(hass, config_entry, mock_client):
    await setup(hass, config_entry, mock_client)
    state = hass.states.get(ENTITY)
    assert state.attributes["source_list"] == ["usb", "hdmi", "streaming"]
    assert state.attributes["source"] == "streaming"


async def test_a_source_with_no_key_keeps_the_hubs_name(hass, config_entry, mock_client):
    """A model with inputs nobody has mapped yet still lists and selects them."""
    await setup(hass, config_entry, mock_client)
    push(
        mock_client,
        FULL_STATE.evolve(
            source=Source(index=6, name="USBDISC"),
            sources=(Source(index=0, name="Streaming"), Source(index=6, name="USBDISC")),
        ),
    )
    await hass.async_block_till_done()
    state = hass.states.get(ENTITY)
    assert state.attributes["source_list"] == ["streaming", "USBDISC"]
    assert state.attributes["source"] == "USBDISC"

    await hass.services.async_call(
        "media_player",
        "select_source",
        {"entity_id": ENTITY, "source": "USBDISC"},
        blocking=True,
    )
    mock_client.async_select_source.assert_awaited_once_with(6)


async def test_selecting_a_source_sends_the_json_index_not_the_position(
    hass, config_entry, mock_client
):
    """`ix` is the device's own numbering, and the list is not sorted by it —
    HDMI is second in the list and `ix` 6."""
    await setup(hass, config_entry, mock_client)
    await hass.services.async_call(
        "media_player",
        "select_source",
        {"entity_id": ENTITY, "source": "hdmi"},
        blocking=True,
    )
    mock_client.async_select_source.assert_awaited_once_with(6)


async def test_a_source_the_hub_does_not_report_is_refused(hass, config_entry, mock_client):
    await setup(hass, config_entry, mock_client)
    with pytest.raises(ServiceValidationError) as raised:
        await hass.services.async_call(
            "media_player",
            "select_source",
            {"entity_id": ENTITY, "source": "Phono"},
            blocking=True,
        )
    assert raised.value.translation_key == "invalid_source"
    mock_client.async_select_source.assert_not_awaited()


@pytest.mark.parametrize(
    ("service", "method"),
    [
        ("media_play", "async_media_play"),
        ("media_pause", "async_media_pause"),
        ("media_stop", "async_media_stop"),
        ("media_next_track", "async_media_next_track"),
        ("media_previous_track", "async_media_previous_track"),
    ],
)
async def test_transport_calls_reach_the_client(hass, config_entry, mock_client, service, method):
    await setup(hass, config_entry, mock_client)
    await hass.services.async_call("media_player", service, {"entity_id": ENTITY}, blocking=True)
    getattr(mock_client, method).assert_awaited_once()


# --- volume and the mute the device does not have ----------------------------


async def test_volume_is_reported_as_a_fraction(hass, config_entry, mock_client):
    await setup(hass, config_entry, mock_client)
    assert hass.states.get(ENTITY).attributes["volume_level"] == 0.28


async def test_setting_the_volume_sends_whole_percent(hass, config_entry, mock_client):
    await setup(hass, config_entry, mock_client)
    await hass.services.async_call(
        "media_player",
        "volume_set",
        {"entity_id": ENTITY, "volume_level": 0.415},
        blocking=True,
    )
    mock_client.async_set_volume.assert_awaited_once_with(42)


async def test_mute_saves_the_volume_and_gives_it_back(hass, config_entry, mock_client):
    """The device has no writable mute, so this is volume 0 and back again.

    The library returns only once the hub has reported the new volume.
    """
    await setup(hass, config_entry, mock_client)

    async def set_volume(level):
        push(mock_client, mock_client.state.evolve(volume=level))

    mock_client.async_set_volume.side_effect = set_volume
    await hass.services.async_call(
        "media_player",
        "volume_mute",
        {"entity_id": ENTITY, "is_volume_muted": True},
        blocking=True,
    )
    mock_client.async_set_volume.assert_awaited_once_with(0)
    assert hass.states.get(ENTITY).attributes["is_volume_muted"] is True

    await hass.services.async_call(
        "media_player",
        "volume_mute",
        {"entity_id": ENTITY, "is_volume_muted": False},
        blocking=True,
    )
    assert mock_client.async_set_volume.await_args.args == (28,)


async def test_the_devices_own_mute_flag_also_reads_as_muted(hass, config_entry, mock_client):
    """Something else can mute this hub, and we would not know we had not."""
    await setup(hass, config_entry, mock_client)
    push(mock_client, FULL_STATE.evolve(muted=True))
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).attributes["is_volume_muted"] is True


async def test_muting_a_hub_already_muted_sends_nothing(hass, config_entry, mock_client):
    """Its volume set to zero would stay there after the remote unmutes it."""
    await setup(hass, config_entry, mock_client)
    push(mock_client, FULL_STATE.evolve(muted=True))
    await hass.async_block_till_done()
    await _mute(hass, True)
    mock_client.async_set_volume.assert_not_awaited()

    push(mock_client, FULL_STATE)
    await hass.async_block_till_done()
    assert _muted_shown(hass) is False


async def test_unmuting_a_hub_muted_by_its_remote_says_why_it_cannot(
    hass, config_entry, mock_client
):
    await setup(hass, config_entry, mock_client)
    push(mock_client, FULL_STATE.evolve(muted=True))
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError) as err:
        await _mute(hass, False)
    assert err.value.translation_key == "muted_by_device"
    mock_client.async_set_volume.assert_not_awaited()


async def test_an_external_volume_change_cancels_the_simulation(hass, config_entry, mock_client):
    """Someone reaches for the remote while Home Assistant thinks it is muting.

    Restoring the old level afterwards would overwrite the choice they just
    made, so the saved value is dropped instead.
    """
    await setup(hass, config_entry, mock_client)
    await hass.services.async_call(
        "media_player",
        "volume_mute",
        {"entity_id": ENTITY, "is_volume_muted": True},
        blocking=True,
    )
    push(mock_client, FULL_STATE.evolve(volume=45))
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).attributes["is_volume_muted"] is False

    mock_client.async_set_volume.reset_mock()
    await hass.services.async_call(
        "media_player",
        "volume_mute",
        {"entity_id": ENTITY, "is_volume_muted": False},
        blocking=True,
    )
    mock_client.async_set_volume.assert_not_awaited()


async def _mute(hass, muted):
    await hass.services.async_call(
        "media_player",
        "volume_mute",
        {"entity_id": ENTITY, "is_volume_muted": muted},
        blocking=True,
    )


def _muted_shown(hass):
    return hass.states.get(ENTITY).attributes["is_volume_muted"]


async def test_muting_a_hub_already_at_zero_still_shows(hass, config_entry, mock_client):
    """The hub pushes nothing for a volume it already has, so nothing else writes."""
    await setup(hass, config_entry, mock_client)
    push(mock_client, FULL_STATE.evolve(volume=0))
    await hass.async_block_till_done()
    for muted in (True, False):
        await _mute(hass, muted)
        assert _muted_shown(hass) is muted


async def test_a_push_before_the_hub_reports_zero_keeps_the_mute(hass, config_entry, mock_client):
    """Anything the hub pushes while the set is in flight still carries the old level."""
    await setup(hass, config_entry, mock_client)

    async def set_volume(level):
        push(mock_client, FULL_STATE.evolve(room_correction=not FULL_STATE.room_correction))
        push(mock_client, FULL_STATE.evolve(volume=level))

    mock_client.async_set_volume.side_effect = set_volume
    await _mute(hass, True)
    assert _muted_shown(hass) is True

    mock_client.async_set_volume.reset_mock()
    await _mute(hass, False)
    mock_client.async_set_volume.assert_awaited_once_with(28)


@pytest.mark.parametrize("level", [0, 0.15])
@pytest.mark.parametrize("volume", [0, 28])
async def test_a_volume_set_from_home_assistant_cancels_the_mute(
    hass, config_entry, mock_client, volume, level
):
    """Also at zero, where the hub already is and pushes nothing."""
    await setup(hass, config_entry, mock_client)
    push(mock_client, FULL_STATE.evolve(volume=volume))

    async def set_volume(level):
        if level != mock_client.state.volume:
            push(mock_client, mock_client.state.evolve(volume=level))

    mock_client.async_set_volume.side_effect = set_volume
    await _mute(hass, True)
    mock_client.async_set_volume.reset_mock()
    await hass.services.async_call(
        "media_player",
        "volume_set",
        {"entity_id": ENTITY, "volume_level": level},
        blocking=True,
    )
    mock_client.async_set_volume.assert_awaited_once_with(round(level * 100))
    assert _muted_shown(hass) is False

    mock_client.async_set_volume.reset_mock()
    await _mute(hass, False)
    mock_client.async_set_volume.assert_not_awaited()


async def test_a_failed_mute_or_unmute_changes_nothing(hass, config_entry, mock_client):
    from aiolibresync import NotConnectedError
    from homeassistant.exceptions import HomeAssistantError

    await setup(hass, config_entry, mock_client)

    async def set_volume(level):
        push(mock_client, mock_client.state.evolve(volume=level))

    mock_client.async_set_volume.side_effect = NotConnectedError("down")
    with pytest.raises(HomeAssistantError):
        await _mute(hass, True)
    assert _muted_shown(hass) is False

    mock_client.async_set_volume.side_effect = set_volume
    await _mute(hass, True)
    mock_client.async_set_volume.side_effect = NotConnectedError("down")
    with pytest.raises(HomeAssistantError):
        await _mute(hass, False)
    assert _muted_shown(hass) is True

    mock_client.async_set_volume.side_effect = set_volume
    mock_client.async_set_volume.reset_mock()
    await _mute(hass, False)
    mock_client.async_set_volume.assert_awaited_once_with(28)
    assert _muted_shown(hass) is False


async def test_the_metadata_reaches_the_card(hass, config_entry, mock_client):
    from aiolibresync import NowPlaying

    await setup(hass, config_entry, mock_client)
    push(
        mock_client,
        FULL_STATE.evolve(
            now_playing=NowPlaying(
                title="La Sentencia",
                artist="Melissa Aldana",
                album="La Sentencia",
                app="TIDAL",
                duration_ms=277597,
            ),
            position_ms=32567,
        ),
    )
    await hass.async_block_till_done()
    attributes = hass.states.get(ENTITY).attributes
    assert attributes["media_title"] == "La Sentencia"
    assert attributes["media_artist"] == "Melissa Aldana"
    assert attributes["media_duration"] == 277
    assert attributes["media_position"] == 32


async def test_a_position_that_moves_as_extrapolated_is_not_written(
    hass, config_entry, mock_client, freezer
):
    """The hub pushes the position every second while playing. Writing each one
    would record a state row per second for as long as music plays."""
    await setup(hass, config_entry, mock_client)
    playing = FULL_STATE.evolve(
        play_state=PlayState.PLAYING, audio_state=PlayState.PLAYING, position_ms=10000
    )
    push(mock_client, playing)
    await hass.async_block_till_done()
    written = hass.states.get(ENTITY)
    assert written.attributes["media_position"] == 10

    freezer.tick(timedelta(seconds=1))
    push(mock_client, playing.evolve(position_ms=11000))
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).last_updated == written.last_updated

    # A seek is written, with the time it was read.
    push(mock_client, playing.evolve(position_ms=90000))
    await hass.async_block_till_done()
    attributes = hass.states.get(ENTITY).attributes
    assert attributes["media_position"] == 90
    assert attributes["media_position_updated_at"] > written.attributes["media_position_updated_at"]


async def test_a_position_that_moves_while_paused_is_written(
    hass, config_entry, mock_client, freezer
):
    """The frontend extrapolates only while playing."""
    await setup(hass, config_entry, mock_client)
    push(mock_client, FULL_STATE.evolve(audio_state=PlayState.PAUSED, position_ms=10000))
    await hass.async_block_till_done()

    freezer.tick(timedelta(seconds=1))
    push(mock_client, FULL_STATE.evolve(audio_state=PlayState.PAUSED, position_ms=11000))
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).attributes["media_position"] == 11


async def test_a_write_for_another_reason_keeps_the_time_the_position_was_read(
    hass, config_entry, mock_client, freezer
):
    """A volume push carries the last position pushed, which may not have been
    written. Stamping it now would move the shown position back."""
    await setup(hass, config_entry, mock_client)
    playing = FULL_STATE.evolve(
        play_state=PlayState.PLAYING, audio_state=PlayState.PLAYING, position_ms=10000
    )
    push(mock_client, playing)
    await hass.async_block_till_done()
    read_at = hass.states.get(ENTITY).attributes["media_position_updated_at"]

    freezer.tick(timedelta(seconds=1))
    push(mock_client, playing.evolve(position_ms=11000))
    freezer.tick(timedelta(milliseconds=900))
    push(mock_client, playing.evolve(position_ms=11000, volume=40))
    await hass.async_block_till_done()
    attributes = hass.states.get(ENTITY).attributes
    assert attributes["volume_level"] == 0.4
    assert attributes["media_position_updated_at"] == read_at


async def test_a_seek_back_to_the_written_position_is_written_with_a_new_time(
    hass, config_entry, mock_client, freezer
):
    """The positions in between were not written, so the stamp is still the old
    one: keeping it would jump the position forward by the time since then."""
    await setup(hass, config_entry, mock_client)
    playing = FULL_STATE.evolve(
        play_state=PlayState.PLAYING, audio_state=PlayState.PLAYING, position_ms=10000
    )
    push(mock_client, playing)
    await hass.async_block_till_done()
    read_at = hass.states.get(ENTITY).attributes["media_position_updated_at"]

    freezer.tick(timedelta(seconds=1))
    push(mock_client, playing.evolve(position_ms=11000))
    freezer.tick(timedelta(seconds=1))
    push(mock_client, playing.evolve(position_ms=12000))

    freezer.tick(timedelta(seconds=1))
    push(mock_client, playing)
    await hass.async_block_till_done()
    attributes = hass.states.get(ENTITY).attributes
    assert attributes["media_position"] == 10
    assert attributes["media_position_updated_at"] - read_at == timedelta(seconds=3)


async def test_resuming_at_the_same_position_does_not_reuse_the_time_of_the_pause(
    hass, config_entry, mock_client, freezer
):
    """The frontend extrapolates from the stamp while playing, so a stamp kept from
    the pause would jump the position forward by the whole paused time."""
    await setup(hass, config_entry, mock_client)
    playing = FULL_STATE.evolve(
        play_state=PlayState.PLAYING, audio_state=PlayState.PLAYING, position_ms=10000
    )
    paused = playing.evolve(play_state=PlayState.PAUSED, audio_state=PlayState.PAUSED)
    push(mock_client, paused)
    await hass.async_block_till_done()
    paused_at = hass.states.get(ENTITY).attributes["media_position_updated_at"]

    freezer.tick(timedelta(minutes=5))
    push(mock_client, playing)
    await hass.async_block_till_done()
    attributes = hass.states.get(ENTITY).attributes
    assert attributes["media_position"] == 10
    assert attributes["media_position_updated_at"] - paused_at >= timedelta(minutes=5)


async def test_mute_is_refused_until_the_hub_reports_its_volume(hass, config_entry, mock_client):
    await setup(hass, config_entry, mock_client)
    push(mock_client, FULL_STATE.evolve(volume=None))
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError) as err:
        await _mute(hass, True)
    assert err.value.translation_key == "volume_unknown"
    mock_client.async_set_volume.assert_not_awaited()


async def test_a_volume_change_right_after_zero_is_confirmed_cancels_the_mute(
    hass, config_entry, mock_client
):
    await setup(hass, config_entry, mock_client)

    async def set_volume(level):
        push(mock_client, FULL_STATE.evolve(volume=level))
        push(mock_client, FULL_STATE.evolve(volume=15))

    mock_client.async_set_volume.side_effect = set_volume
    await _mute(hass, True)
    assert _muted_shown(hass) is False
    mock_client.async_set_volume.reset_mock()
    await _mute(hass, False)
    mock_client.async_set_volume.assert_not_awaited()


async def test_a_hub_also_muted_by_its_remote_keeps_the_saved_volume(
    hass, config_entry, mock_client
):
    await setup(hass, config_entry, mock_client)

    async def set_volume(level):
        push(mock_client, mock_client.state.evolve(volume=level))

    mock_client.async_set_volume.side_effect = set_volume
    await _mute(hass, True)
    push(mock_client, mock_client.state.evolve(muted=True))
    await hass.async_block_till_done()
    mock_client.async_set_volume.reset_mock()
    with pytest.raises(ServiceValidationError):
        await _mute(hass, False)
    mock_client.async_set_volume.assert_not_awaited()

    push(mock_client, mock_client.state.evolve(muted=False))
    await hass.async_block_till_done()
    await _mute(hass, False)
    mock_client.async_set_volume.assert_awaited_once_with(28)


async def test_the_mute_survives_a_reload_while_the_hub_stays_at_zero(
    hass, config_entry, mock_client
):
    await setup(hass, config_entry, mock_client)

    async def set_volume(level):
        push(mock_client, mock_client.state.evolve(volume=level))

    mock_client.async_set_volume.side_effect = set_volume
    await _mute(hass, True)
    with patch("custom_components.libresync.LibreSyncClient", return_value=mock_client):
        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done()
    assert _muted_shown(hass) is True
    assert "libresync_muted_volume" not in hass.states.get(ENTITY).attributes
    mock_client.async_set_volume.reset_mock()
    await _mute(hass, False)
    mock_client.async_set_volume.assert_awaited_once_with(28)


async def test_the_mute_saved_by_0_2_8_is_taken_back(hass, config_entry, mock_client):
    from homeassistant.core import State
    from pytest_homeassistant_custom_component.common import mock_restore_cache

    mock_restore_cache(hass, [State(ENTITY, "idle", {"libresync_muted_volume": 33})])
    mock_client.state = FULL_STATE.evolve(volume=0)
    await setup(hass, config_entry, mock_client)
    assert _muted_shown(hass) is True
    await _mute(hass, False)
    mock_client.async_set_volume.assert_awaited_once_with(33)


@pytest.mark.parametrize(("reported", "muted"), [(0, True), (15, False)])
async def test_a_saved_mute_waits_for_the_hubs_first_volume_report(
    hass, config_entry, mock_client, reported, muted
):
    """The hub is available a few milliseconds before it reports its volume."""
    await setup(hass, config_entry, mock_client)

    async def set_volume(level):
        push(mock_client, mock_client.state.evolve(volume=level))

    mock_client.async_set_volume.side_effect = set_volume
    await _mute(hass, True)
    await hass.config_entries.async_unload(config_entry.entry_id)
    mock_client.state = FULL_STATE.evolve(volume=None)
    with patch("custom_components.libresync.LibreSyncClient", return_value=mock_client):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert _muted_shown(hass) is False

    push(mock_client, FULL_STATE.evolve(volume=reported))
    await hass.async_block_till_done()
    assert _muted_shown(hass) is muted


async def test_unmute_waits_until_a_restored_mute_is_decided(hass, config_entry, mock_client):
    await setup(hass, config_entry, mock_client)

    async def set_volume(level):
        push(mock_client, mock_client.state.evolve(volume=level))

    mock_client.async_set_volume.side_effect = set_volume
    await _mute(hass, True)
    await hass.config_entries.async_unload(config_entry.entry_id)
    mock_client.state = FULL_STATE.evolve(volume=None)
    with patch("custom_components.libresync.LibreSyncClient", return_value=mock_client):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    mock_client.async_set_volume.reset_mock()
    with pytest.raises(ServiceValidationError) as err:
        await _mute(hass, False)
    assert err.value.translation_key == "volume_unknown"
    mock_client.async_set_volume.assert_not_awaited()

    push(mock_client, FULL_STATE.evolve(volume=0))
    await hass.async_block_till_done()
    await _mute(hass, False)
    mock_client.async_set_volume.assert_awaited_once_with(28)

"""The client certificate an owner supplies for a newer hub's port 7777.

Every certificate here is minted when the tests run: no key belongs in this
repository, whoever it was made for.
"""

import asyncio
import datetime
import ssl
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple
from unittest.mock import AsyncMock, create_autospec, patch
from uuid import uuid4

import pytest
from aiolibresync import LibreSyncClient, NotConnectedError, PlayState
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    Encoding,
    NoEncryption,
    PrivateFormat,
)
from cryptography.x509.oid import NameOID
from homeassistant.components.media_player import MediaPlayerEntityFeature, MediaPlayerState
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.libresync.certificate import (
    CertificateError,
    build_context,
    parse_certificate,
    parse_key,
)
from custom_components.libresync.const import (
    CONF_CLIENT_CERT,
    CONF_CLIENT_KEY,
    CONF_MODULE,
    DOMAIN,
    TLS_POLL_INTERVAL,
)
from custom_components.libresync.diagnostics import async_get_config_entry_diagnostics

from .conftest import FULL_STATE, HOST, push

MAC = "01:23:45:67:89:ab"
ENTITY = "media_player.stereo_hub"


class Pair(NamedTuple):
    cert: bytes
    key: bytes
    encrypted_key: bytes

    @property
    def options(self) -> dict[str, str]:
        return {
            CONF_CLIENT_CERT: parse_certificate(self.cert),
            CONF_CLIENT_KEY: parse_key(self.key),
        }


def _mint(name: str) -> Pair:
    """A self-signed certificate, which is its own authority."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )

    def pem(encryption) -> bytes:
        return key.private_bytes(Encoding.PEM, PrivateFormat.TraditionalOpenSSL, encryption)

    return Pair(
        cert.public_bytes(Encoding.PEM), pem(NoEncryption()), pem(BestAvailableEncryption(b"pw"))
    )


@pytest.fixture(scope="module")
def owner() -> Pair:
    return _mint("client.invalid")


@pytest.fixture(scope="module")
def other() -> Pair:
    return _mint("other.invalid")


# --- the files ------------------------------------------------------------------


def test_only_the_certificate_and_the_key_are_taken_from_the_files(owner):
    """Both in one file, among the text that tools such as openssl add."""
    both = b"Bag Attributes\n  friendlyName: x\n" + owner.cert + b"Key Attributes\n" + owner.key
    certificate, key = parse_certificate(both), parse_key(both)
    assert certificate.encode() == owner.cert
    assert "PRIVATE KEY" not in certificate
    assert key.startswith("-----BEGIN PRIVATE KEY-----")
    assert key.count("-----BEGIN") == 1
    assert key == parse_key(owner.key)


@pytest.mark.parametrize("data", [b"", b"\x30\x82\x01", b"-----BEGIN CERTIFICATE-----\nx\n"])
def test_a_file_without_what_it_should_hold_is_refused(data):
    with pytest.raises(CertificateError, match="invalid_certificate"):
        parse_certificate(data)
    with pytest.raises(CertificateError, match="invalid_key"):
        parse_key(data)


def test_a_key_with_a_password_is_refused_without_asking_for_it(owner):
    """OpenSSL would ask on the terminal, and block there for ever."""
    with pytest.raises(CertificateError, match="encrypted_key"):
        parse_key(owner.encrypted_key)


def test_a_key_of_another_certificate_is_refused(owner, other):
    with pytest.raises(CertificateError, match="unusable_certificate"):
        build_context(owner.options | {CONF_CLIENT_KEY: other.options[CONF_CLIENT_KEY]})


def test_the_clients_own_certificate_need_not_come_first(owner, other):
    """OpenSSL takes the first as the client's, and exports vary in their order.
    With another one first, it refuses the key."""
    chain = Pair(other.cert + owner.cert, owner.key, owner.encrypted_key)
    assert chain.options[CONF_CLIENT_CERT].count("BEGIN CERTIFICATE") == 2
    build_context(chain.options)


def test_a_key_of_an_unsupported_kind_is_reported(owner):
    with (
        patch(
            "custom_components.libresync.certificate.load_pem_private_key",
            side_effect=UnsupportedAlgorithm("curve"),
        ),
        pytest.raises(CertificateError, match="invalid_key"),
    ):
        parse_key(owner.key)


def test_a_certificate_whose_key_is_of_an_unsupported_kind_is_reported(owner):
    """It parses: only its public key cannot be read."""
    options = owner.options
    with (
        patch(
            "custom_components.libresync.certificate.load_pem_x509_certificates",
            side_effect=UnsupportedAlgorithm("oid"),
        ),
        pytest.raises(CertificateError, match="unusable_certificate"),
    ):
        build_context(options)


def test_no_key_is_left_on_disk(owner, other, tmp_path):
    with patch("tempfile.tempdir", str(tmp_path)):
        build_context(owner.options)
        with pytest.raises(CertificateError):
            build_context(owner.options | {CONF_CLIENT_KEY: other.options[CONF_CLIENT_KEY]})
    assert list(tmp_path.iterdir()) == []


@pytest.fixture
def hub_context(owner, tmp_path) -> ssl.SSLContext:
    """The hub's end of 7777: TLS 1.2, a client certificate required, and one of
    its own that names another host."""
    hub = _mint("hub.invalid")
    (tmp_path / "hub.pem").write_bytes(hub.cert + hub.key)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_cert_chain(tmp_path / "hub.pem")
    context.load_verify_locations(cadata=owner.cert.decode())
    return context


async def test_a_hub_that_wants_the_certificate_accepts_the_context(
    socket_enabled, owner, hub_context
):
    """A real handshake, since the rest of these tests never opens a socket."""

    async def greet(_reader, writer) -> None:
        writer.write(b"hello")
        writer.close()

    server = await asyncio.start_server(greet, "127.0.0.1", 0, ssl=hub_context)
    port = server.sockets[0].getsockname()[1]
    try:
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", port, ssl=build_context(owner.options)
        )
        assert await reader.read() == b"hello"
        writer.close()
    finally:
        server.close()


# --- setup ----------------------------------------------------------------------


def _entry(options=None, module="LS10") -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Stereo Hub",
        unique_id=MAC,
        data={CONF_HOST: HOST, CONF_MODULE: module},
        options=options or {},
    )


@contextmanager
def _client(mock_client, control=True):
    """The one client that setup and the options flow both build."""
    probe = AsyncMock(return_value=control)
    with (
        patch(
            "custom_components.libresync.LibreSyncClient", return_value=mock_client
        ) as constructor,
        patch("custom_components.libresync.config_flow.LibreSyncClient", return_value=mock_client),
        patch("custom_components.libresync.async_probe_control", probe),
        patch("custom_components.libresync.config_flow.async_probe_control", probe),
    ):
        yield constructor


async def _setup(hass, entry, mock_client, control=True):
    mock_client.module = entry.data[CONF_MODULE]
    entry.add_to_hass(hass)
    with _client(mock_client, control) as constructor:
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return constructor


async def test_with_a_certificate_a_newer_hub_is_a_full_media_player(
    hass, mock_client, owner, entity_registry
):
    entry = _entry(owner.options)
    # No audio report reaches an LS10 hub's 50006: the play state is 7777's.
    mock_client.state = FULL_STATE.evolve(audio_state=None, play_state=PlayState.PLAYING)
    constructor = await _setup(hass, entry, mock_client)

    kwargs = constructor.call_args.kwargs
    assert isinstance(kwargs.pop("media_ssl"), ssl.SSLContext)
    # Power is polled as often as without it: 7777 does not report it.
    assert kwargs == {"media": True, "module": "LS10", "poll_interval": TLS_POLL_INTERVAL}

    state = hass.states.get(ENTITY)
    assert state.state == MediaPlayerState.PLAYING
    assert state.attributes["volume_level"] == 0.28
    features = state.attributes["supported_features"]
    assert features & MediaPlayerEntityFeature.VOLUME_SET
    assert features & MediaPlayerEntityFeature.PLAY

    # Manual EQ and the presets are 50006's, and still not decoded there.
    entities = {
        e.entity_id for e in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    }
    assert entities == {ENTITY, "switch.stereo_hub_power", "switch.stereo_hub_room_correction"}

    push(mock_client, mock_client.state.evolve(volume=40))
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).attributes["volume_level"] == 0.4


@pytest.mark.parametrize(
    ("power", "play_state", "state"),
    [
        (False, PlayState.PLAYING, MediaPlayerState.OFF),
        (True, PlayState.PAUSED, MediaPlayerState.PAUSED),
        (None, PlayState.PAUSED, MediaPlayerState.PAUSED),
        (True, None, MediaPlayerState.ON),
        (None, None, "unknown"),
    ],
)
async def test_a_newer_hub_that_is_off_is_off_whatever_its_renderer_says(
    hass, mock_client, owner, power, play_state, state
):
    """The original hub's renderer answers PLAYING while off, and its audio
    report corrects it. These hubs send none."""
    mock_client.state = FULL_STATE.evolve(power=power, audio_state=None, play_state=play_state)
    await _setup(hass, _entry(owner.options), mock_client)
    assert hass.states.get(ENTITY).state == state


@pytest.mark.parametrize(
    ("control", "reason"), [(True, "with the client certificate"), (False, "on its control ports")]
)
async def test_a_hub_that_refuses_the_certificate_is_told_from_one_that_is_off(
    hass, mock_client, owner, control, reason
):
    mock_client.async_connect.side_effect = NotConnectedError("no answer")
    entry = _entry(owner.options)
    await _setup(hass, entry, mock_client, control)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert reason in entry.reason


async def test_a_certificate_openssl_no_longer_takes_fails_setup(hass, mock_client, owner, other):
    entry = _entry(owner.options | {CONF_CLIENT_KEY: other.options[CONF_CLIENT_KEY]})
    constructor = await _setup(hass, entry, mock_client)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "Replace or remove it" in entry.reason
    constructor.assert_not_called()


async def test_diagnostics_of_a_setup_that_failed_can_be_downloaded(
    hass, mock_client, owner, other
):
    entry = _entry(owner.options | {CONF_CLIENT_KEY: other.options[CONF_CLIENT_KEY]})
    await _setup(hass, entry, mock_client)
    dump = await async_get_config_entry_diagnostics(hass, entry)
    assert dump["client"] is None
    assert dump["entry"]["client_certificate"] is True


async def test_a_hub_that_was_off_does_not_count_that_time_as_played(
    hass, mock_client, owner, freezer
):
    """Its renderer goes on saying PLAYING, at the position it had."""
    playing = FULL_STATE.evolve(audio_state=None, play_state=PlayState.PLAYING, position_ms=35_000)
    mock_client.state = playing
    await _setup(hass, _entry(owner.options), mock_client)
    push(mock_client, playing.evolve(power=False))
    freezer.tick(datetime.timedelta(hours=1))
    push(mock_client, playing)
    await hass.async_block_till_done()
    state = hass.states.get(ENTITY)
    assert state.state == MediaPlayerState.PLAYING
    assert state.attributes["media_position_updated_at"] == dt_util.utcnow()


async def test_diagnostics_say_there_is_a_certificate_and_nothing_of_it(hass, mock_client, owner):
    entry = _entry(owner.options)
    await _setup(hass, entry, mock_client)
    dump = await async_get_config_entry_diagnostics(hass, entry)
    assert dump["entry"]["client_certificate"] is True
    assert "BEGIN" not in str(dump)


# --- the options ----------------------------------------------------------------


@pytest.fixture
def upload(tmp_path):
    """Files as the frontend uploads them: an id each, gone once read."""
    files: dict[str, Path] = {}

    @contextmanager
    def process(_hass, file_id):
        if file_id not in files:
            raise ValueError("File does not exist")
        path = files.pop(file_id)
        try:
            yield path
        finally:
            path.unlink()

    def add(data: bytes) -> str:
        file_id = str(uuid4())
        files[file_id] = tmp_path / file_id
        files[file_id].write_bytes(data)
        return file_id

    with patch("custom_components.libresync.config_flow.process_uploaded_file", process):
        yield add
    assert files == {}


async def _submit(hass, flow, upload, cert: bytes, key: bytes):
    return await hass.config_entries.options.async_configure(
        flow["flow_id"], {CONF_CLIENT_CERT: upload(cert), CONF_CLIENT_KEY: upload(key)}
    )


@pytest.fixture
def checker():
    """The options flow's own client, apart from the entry's."""
    client = create_autospec(LibreSyncClient, instance=True)
    with patch(
        "custom_components.libresync.config_flow.LibreSyncClient", return_value=client
    ) as constructor:
        client.constructor = constructor
        yield client


@pytest.mark.parametrize("before", ["none", "same"])
async def test_an_uploaded_certificate_is_checked_saved_and_used(
    hass, mock_client, owner, upload, checker, before
):
    """The same one again is no change, and must reload the entry all the same:
    the check's session may have cost the running one its pushes."""
    entry = _entry(owner.options if before == "same" else None)
    mock_client.module = "LS10"
    entry.add_to_hass(hass)
    with patch("custom_components.libresync.LibreSyncClient", return_value=mock_client) as running:
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        mock_client.async_connect.reset_mock()
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        if before == "same":
            flow = await hass.config_entries.options.async_configure(
                flow["flow_id"], {"next_step_id": "certificate"}
            )
        assert flow["step_id"] == "certificate"
        result = await _submit(hass, flow, upload, owner.cert, owner.key)
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(entry.options) == owner.options
    # The check, over TLS, and closed again.
    assert checker.constructor.call_args.args == (HOST,)
    assert isinstance(checker.constructor.call_args.kwargs["media_ssl"], ssl.SSLContext)
    checker.async_connect.assert_awaited_once()
    checker.async_disconnect.assert_awaited_once()
    # The entry, reloaded with it.
    mock_client.async_disconnect.assert_awaited_once()
    mock_client.async_connect.assert_awaited_once()
    assert isinstance(running.call_args.kwargs["media_ssl"], ssl.SSLContext)
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    ("cert", "key", "errors"),
    [
        ("junk", "key", {CONF_CLIENT_CERT: "invalid_certificate"}),
        ("cert", "junk", {CONF_CLIENT_KEY: "invalid_key"}),
        ("cert", "encrypted_key", {CONF_CLIENT_KEY: "encrypted_key"}),
        ("cert", "other_key", {"base": "unusable_certificate"}),
        (
            "junk",
            "junk",
            {CONF_CLIENT_CERT: "invalid_certificate", CONF_CLIENT_KEY: "invalid_key"},
        ),
    ],
)
async def test_files_that_cannot_work_are_refused_before_asking_the_hub(
    hass, mock_client, owner, other, upload, cert, key, errors
):
    files = {**owner._asdict(), "junk": b"junk", "other_key": other.key}
    entry = _entry()
    entry.add_to_hass(hass)
    with _client(mock_client):
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        result = await _submit(hass, flow, upload, files[cert], files[key])
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == errors
        mock_client.async_connect.assert_not_awaited()
        # The same form takes the right files afterwards.
        result = await _submit(hass, result, upload, owner.cert, owner.key)
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_an_upload_that_expired_is_reported(hass, mock_client):
    entry = _entry()
    entry.add_to_hass(hass)
    with (
        _client(mock_client),
        patch(
            "custom_components.libresync.config_flow.process_uploaded_file",
            side_effect=ValueError("File does not exist"),
        ),
    ):
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            flow["flow_id"], {CONF_CLIENT_CERT: str(uuid4()), CONF_CLIENT_KEY: str(uuid4())}
        )
    assert result["errors"] == {
        CONF_CLIENT_CERT: "invalid_certificate",
        CONF_CLIENT_KEY: "invalid_key",
    }


@pytest.mark.parametrize(
    ("control", "error"), [(True, "certificate_refused"), (False, "cannot_connect")]
)
async def test_a_certificate_the_hub_does_not_open_to_is_not_saved(
    hass, mock_client, owner, upload, control, error
):
    entry = _entry()
    entry.add_to_hass(hass)
    mock_client.async_connect.side_effect = NotConnectedError("no answer")
    with _client(mock_client, control):
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        result = await _submit(hass, flow, upload, owner.cert, owner.key)
    assert result["errors"] == {"base": error}
    assert dict(entry.options) == {}


async def test_a_certificate_can_be_replaced(hass, mock_client, owner, other, upload):
    entry = _entry(owner.options)
    await _setup(hass, entry, mock_client)
    with _client(mock_client):
        menu = await hass.config_entries.options.async_init(entry.entry_id)
        assert menu["type"] is FlowResultType.MENU
        flow = await hass.config_entries.options.async_configure(
            menu["flow_id"], {"next_step_id": "certificate"}
        )
        await _submit(hass, flow, upload, other.cert, other.key)
        await hass.async_block_till_done()
    assert dict(entry.options) == other.options


async def test_removing_the_certificate_asks_and_goes_back_to_50006(hass, mock_client, owner):
    entry = _entry(owner.options)
    await _setup(hass, entry, mock_client)
    with _client(mock_client) as constructor:
        menu = await hass.config_entries.options.async_init(entry.entry_id)
        form = await hass.config_entries.options.async_configure(
            menu["flow_id"], {"next_step_id": "remove_certificate"}
        )
        assert form["type"] is FlowResultType.FORM
        assert dict(entry.options) == owner.options
        await hass.config_entries.options.async_configure(form["flow_id"], {})
        await hass.async_block_till_done()
    assert dict(entry.options) == {}
    assert constructor.call_args.kwargs["media"] is False
    assert constructor.call_args.kwargs["media_ssl"] is None


@pytest.mark.parametrize(("module", "offered"), [("LS10", True), ("LS9", False)])
async def test_only_a_newer_hub_has_options(hass, module, offered):
    entry = _entry(module=module)
    entry.add_to_hass(hass)
    assert entry.supports_options is offered


@pytest.mark.parametrize("module", ["LS10", "LS9"])
async def test_options_asked_for_before_the_module_is_known(hass, module):
    """Home Assistant keeps the first answer, so a hub silent on LSSDP when it
    was added must not be left with a no."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=MAC, data={CONF_HOST: HOST})
    entry.add_to_hass(hass)
    assert entry.supports_options is True
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_MODULE: module})

    result = await hass.config_entries.options.async_init(entry.entry_id)
    if module == "LS10":
        assert result["step_id"] == "certificate"
    else:
        assert result["reason"] == "no_certificate_needed"

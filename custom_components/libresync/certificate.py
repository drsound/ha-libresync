"""The client certificate an owner supplies for port 7777 of a newer hub.

Those hubs open 7777 only to a client that presents a certificate they accept.
None comes with this integration: the owner uploads one in the entry's options,
and it is kept there, as PEM text, on that Home Assistant only.

Everything here blocks, on parsing or on files, and belongs in the executor.
"""

import logging
import ssl
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    load_pem_private_key,
)
from cryptography.x509 import load_pem_x509_certificates

from .const import CONF_CLIENT_CERT, CONF_CLIENT_KEY

_LOGGER = logging.getLogger(__name__)


class CertificateError(Exception):
    """A certificate or key that cannot be used. `reason` is its translation key."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def parse_certificate(data: bytes) -> str:
    """The certificates in a PEM file, and nothing else that was in it."""
    try:
        certificates = load_pem_x509_certificates(data)
    except (ValueError, UnsupportedAlgorithm) as err:
        raise CertificateError("invalid_certificate") from err
    return "".join(cert.public_bytes(Encoding.PEM).decode() for cert in certificates)


def parse_key(data: bytes) -> str:
    """The private key in a PEM file, and nothing else that was in it."""
    try:
        key = load_pem_private_key(data, password=None)
    except TypeError as err:  # how it says that the key needs a password
        raise CertificateError("encrypted_key") from err
    except (ValueError, UnsupportedAlgorithm) as err:
        raise CertificateError("invalid_key") from err
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()


def build_context(options: Mapping[str, Any]) -> ssl.SSLContext:
    """A TLS client that presents the certificate in `options`.

    The hub's own certificate is not checked: it names neither the hub's address
    nor an authority this could know. That leaves 7777 no weaker than on the
    original hub, where it is plain TCP, and as 50006 is on every hub. The key
    is never sent: the handshake only proves that the client has it.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        certificates = _own_first(options)
    except (ValueError, UnsupportedAlgorithm) as err:
        _LOGGER.warning("The client certificate cannot be used: %s", type(err).__name__)
        raise CertificateError("unusable_certificate") from err
    # `ssl` loads a key only from a file. The directory is readable by this user
    # alone, and gone when the block ends.
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory, "client.pem")
        path.write_text(certificates + options[CONF_CLIENT_KEY], encoding="ascii")
        try:
            context.load_cert_chain(path)
        except ssl.SSLError as err:
            # A key of another certificate, or a certificate too weak for this
            # system's OpenSSL. The reason is OpenSSL's, and quotes neither.
            _LOGGER.warning("The client certificate cannot be used: %s", err.reason)
            raise CertificateError("unusable_certificate") from err
    return context


def _own_first(options: Mapping[str, Any]) -> str:
    """The certificates, the key's own before those of its issuers.

    OpenSSL takes the first as the client's, and the tools that write these
    files do not all put it there.
    """
    key = load_pem_private_key(options[CONF_CLIENT_KEY].encode(), password=None).public_key()
    certificates = load_pem_x509_certificates(options[CONF_CLIENT_CERT].encode())
    certificates.sort(key=lambda certificate: certificate.public_key() != key)
    return "".join(cert.public_bytes(Encoding.PEM).decode() for cert in certificates)

"""AES-256-GCM encryption of stored album link tokens (ADR-0014).

A stored blob is standard base64 of: key version (1 byte) || nonce (12 bytes) || ciphertext
and tag. The library ID is the associated data, so a blob copied to another library does not
decrypt. Nothing here ever puts a key, token or blob in an error message.
"""

from __future__ import annotations

import base64
import binascii
import os
from typing import NoReturn

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

from frameflow.config.exceptions import ConfigurationError
from frameflow.domain.models import is_valid_library_id

KEY_VERSION = 1
MAX_KEY_VERSION = 255
KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16
_MIN_BLOB_BYTES = 1 + NONCE_BYTES + TAG_BYTES + 1

KEY_GENERATOR = (
    'python3 -c "import base64, secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())"'
)
_KEY_RULE = (
    "FRAMEFLOW_LINK_KEY must be 32 random bytes, base64-encoded "
    f"(generate one with: {KEY_GENERATOR})"
)


class LinkCryptoError(Exception):
    """Base class for stored-link encryption errors. Messages hold no secret."""


class LinkDecryptError(LinkCryptoError):
    """A stored link did not decrypt: wrong key, moved blob or corrupted data."""

    def __init__(self, library_id: str) -> None:
        super().__init__(
            f"stored link for library '{library_id}' could not be decrypted "
            "(wrong FRAMEFLOW_LINK_KEY, or the data was moved or corrupted)"
        )
        self.library_id = library_id


class UnknownKeyVersionError(LinkCryptoError):
    """A stored link names a key version this FrameFlow does not have."""

    def __init__(self, library_id: str, version: int) -> None:
        super().__init__(
            f"stored link for library '{library_id}' uses key version {version}, "
            "which this FrameFlow does not have"
        )
        self.library_id = library_id
        self.version = version


def decode_link_key(secret: SecretStr) -> bytes:
    """Return the 32-byte key from FRAMEFLOW_LINK_KEY (strict standard base64).

    Raises ConfigurationError, without the key or the decoder's error, if it is malformed.
    """

    try:
        key = base64.b64decode(secret.get_secret_value().strip(), validate=True)
    except (binascii.Error, ValueError):
        raise ConfigurationError(_KEY_RULE) from None
    if len(key) != KEY_BYTES:
        raise ConfigurationError(_KEY_RULE)
    return key


class LinkCipher:
    """Encrypts and decrypts link tokens with one AES-256-GCM key.

    The raw key is held only inside the AESGCM object. The cipher has no key attribute, its
    repr shows only the key version, and it cannot be pickled.

    A cipher built with lenient=True is the running server's: it holds the one key it was
    given and decrypts whatever version byte the blob carries (the GCM tag, not the byte,
    proves the key is right), so a rotated database works as soon as the key is swapped.
    """

    __slots__ = ("_aead", "_lenient", "_version")

    def __init__(self, key: bytes, version: int = KEY_VERSION, *, lenient: bool = False) -> None:
        if len(key) != KEY_BYTES:
            raise ValueError("link key must be 32 bytes")
        if not KEY_VERSION <= version <= MAX_KEY_VERSION:
            raise ValueError(f"unsupported link key version {version}")
        self._aead = AESGCM(key)
        self._version = version
        self._lenient = lenient

    def encrypt(self, library_id: str, token: str) -> str:
        """Return the base64 blob for token, bound to library_id."""

        aad = _aad(library_id)
        if not token:
            raise ValueError("token must not be empty")
        nonce = os.urandom(NONCE_BYTES)
        sealed = self._aead.encrypt(nonce, token.encode("utf-8"), aad)
        return base64.b64encode(bytes([self._version]) + nonce + sealed).decode("ascii")

    def decrypt(self, library_id: str, blob: str) -> str:
        """Return the token stored in blob for library_id.

        Raises LinkDecryptError or UnknownKeyVersionError, with no secret in the message.
        """

        aad = _aad(library_id)
        try:
            raw = base64.b64decode(blob, validate=True)
        except (binascii.Error, ValueError):
            raise LinkDecryptError(library_id) from None
        if len(raw) < _MIN_BLOB_BYTES:
            raise LinkDecryptError(library_id)
        if raw[0] != self._version and not self._lenient:
            raise UnknownKeyVersionError(library_id, raw[0])
        nonce, sealed = raw[1 : 1 + NONCE_BYTES], raw[1 + NONCE_BYTES :]
        try:
            return self._aead.decrypt(nonce, sealed, aad).decode("utf-8")
        except (InvalidTag, UnicodeDecodeError, ValueError):
            raise LinkDecryptError(library_id) from None

    def __repr__(self) -> str:
        return f"LinkCipher(version={self._version})"

    def __reduce__(self) -> NoReturn:
        raise TypeError("LinkCipher cannot be pickled")


class KeyRing:
    """Several key versions at once: decrypts any known version, encrypts with the newest.

    Used by `admin key rotate` to read under the old key and write under the new one. Like
    LinkCipher it has no key attribute and shows only version numbers.
    """

    __slots__ = ("_ciphers",)

    def __init__(self, keys: dict[int, bytes]) -> None:
        if not keys:
            raise ValueError("a key ring needs at least one key")
        self._ciphers = {version: LinkCipher(key, version) for version, key in keys.items()}

    @property
    def newest(self) -> int:
        return max(self._ciphers)

    def encrypt(self, library_id: str, token: str) -> str:
        return self._ciphers[self.newest].encrypt(library_id, token)

    def decrypt(self, library_id: str, blob: str) -> str:
        """Decrypt under the version the blob names. Raises the LinkCipher errors."""

        version = blob_version(library_id, blob)
        cipher = self._ciphers.get(version)
        if cipher is None:
            raise UnknownKeyVersionError(library_id, version)
        return cipher.decrypt(library_id, blob)

    def __repr__(self) -> str:
        return f"KeyRing(versions={sorted(self._ciphers)})"

    def __reduce__(self) -> NoReturn:
        raise TypeError("KeyRing cannot be pickled")


def blob_version(library_id: str, blob: str) -> int:
    """Return the key version a stored blob names. Raises LinkDecryptError if it is malformed."""

    try:
        raw = base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError):
        raise LinkDecryptError(library_id) from None
    if len(raw) < _MIN_BLOB_BYTES:
        raise LinkDecryptError(library_id)
    return raw[0]


def cipher_from_key(secret: SecretStr, version: int | None = None) -> LinkCipher:
    """Return a cipher for FRAMEFLOW_LINK_KEY. Raises ConfigurationError if it is malformed.

    With no version the cipher is the server's lenient one (reads any version, writes 1). The
    CLI passes the version the stored links use, so a new link matches the rest.
    """

    key = decode_link_key(secret)
    if version is None:
        return LinkCipher(key, lenient=True)
    return LinkCipher(key, version)


def _aad(library_id: str) -> bytes:
    if not is_valid_library_id(library_id):
        raise ValueError("invalid library ID")
    return library_id.encode("ascii")

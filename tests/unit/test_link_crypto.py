"""AES-256-GCM link encryption (ADR-0014). Synthetic key and token only."""

import base64

import pytest
from pydantic import SecretStr

from frameflow.config import ConfigurationError
from frameflow.security import (
    LinkCipher,
    LinkDecryptError,
    UnknownKeyVersionError,
    decode_link_key,
)
from frameflow.security.link_crypto import NONCE_BYTES, TAG_BYTES, cipher_from_key

pytestmark = pytest.mark.unit

KEY = b"KEYSYNTH" * 4
KEY_B64 = base64.b64encode(KEY).decode()
OTHER_KEY = b"OTHERKEY" * 4
TOKEN = "LINKTOKENSYNTH0123456789abcd"  # noqa: S105 - synthetic


def _secret_free(text: str, blob: str = "") -> None:
    for secret in (TOKEN, KEY_B64, KEY.decode(), "KEYSYNTH", blob):
        if secret:
            assert secret not in text


def test_encrypt_decrypt_round_trip() -> None:
    cipher = LinkCipher(KEY)
    blob = cipher.encrypt("smiths", TOKEN)

    assert cipher.decrypt("smiths", blob) == TOKEN
    assert TOKEN not in blob


def test_each_encrypt_uses_a_fresh_nonce() -> None:
    cipher = LinkCipher(KEY)

    assert cipher.encrypt("smiths", TOKEN) != cipher.encrypt("smiths", TOKEN)


def test_blob_layout_version_nonce_tag() -> None:
    raw = base64.b64decode(LinkCipher(KEY).encrypt("smiths", TOKEN), validate=True)

    assert raw[0] == 1
    assert len(raw) == 1 + NONCE_BYTES + len(TOKEN) + TAG_BYTES


def test_aad_mismatch_fails() -> None:
    cipher = LinkCipher(KEY)
    blob = cipher.encrypt("smiths", TOKEN)

    with pytest.raises(LinkDecryptError, match="'joneses'"):
        cipher.decrypt("joneses", blob)


def test_wrong_key_fails_without_secret_in_message() -> None:
    blob = LinkCipher(KEY).encrypt("smiths", TOKEN)

    with pytest.raises(LinkDecryptError) as info:
        LinkCipher(OTHER_KEY).decrypt("smiths", blob)

    error = info.value
    assert error.library_id == "smiths"
    assert error.__cause__ is None
    assert error.__suppress_context__ is True
    for text in (str(error), repr(error), str(error.__context__), repr(error.__context__)):
        _secret_free(text, blob)


def test_unknown_key_version_is_a_clean_error() -> None:
    raw = bytearray(base64.b64decode(LinkCipher(KEY).encrypt("smiths", TOKEN)))
    raw[0] = 7
    blob = base64.b64encode(bytes(raw)).decode()

    with pytest.raises(UnknownKeyVersionError, match="version 7") as info:
        LinkCipher(KEY).decrypt("smiths", blob)

    _secret_free(str(info.value), blob)


@pytest.mark.parametrize(
    "blob",
    [
        "",
        "not base64!",
        base64.b64encode(b"\x01" + b"\x00" * 20).decode(),  # truncated
        base64.b64encode(b"\x01" + b"\x00" * 40).decode(),  # right size, wrong tag
    ],
)
def test_bad_blob_is_a_clean_error(blob: str) -> None:
    with pytest.raises(LinkDecryptError) as info:
        LinkCipher(KEY).decrypt("smiths", blob)

    assert info.value.__cause__ is None


def test_cipher_repr_hides_key_and_refuses_pickle() -> None:
    import pickle

    cipher = LinkCipher(KEY)

    assert repr(cipher) == "LinkCipher(version=1)"
    assert not hasattr(cipher, "key")
    with pytest.raises(TypeError, match="pickled"):
        pickle.dumps(cipher)


def test_cipher_rejects_bad_key_length_version_and_inputs() -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        LinkCipher(KEY[:31])
    with pytest.raises(ValueError, match="version"):
        LinkCipher(KEY, version=2)
    with pytest.raises(ValueError, match="empty"):
        LinkCipher(KEY).encrypt("smiths", "")
    with pytest.raises(ValueError, match="library ID"):
        LinkCipher(KEY).encrypt("Bad/ID", TOKEN)


def test_decode_link_key_accepts_standard_base64_with_whitespace() -> None:
    assert decode_link_key(SecretStr(f"  {KEY_B64}\n")) == KEY
    assert repr(cipher_from_key(SecretStr(KEY_B64))) == "LinkCipher(version=1)"


@pytest.mark.parametrize(
    "value",
    [
        "not base64!!",
        base64.b64encode(b"K" * 31).decode(),
        base64.b64encode(b"K" * 33).decode(),
        base64.urlsafe_b64encode(b"\xfb\xff" * 16).decode(),  # URL-safe alphabet: '-' and '_'
        "",
    ],
)
def test_malformed_key_is_refused_without_echo(value: str) -> None:
    with pytest.raises(ConfigurationError, match="FRAMEFLOW_LINK_KEY") as info:
        decode_link_key(SecretStr(value))

    assert info.value.__cause__ is None
    if value:
        assert value not in str(info.value)

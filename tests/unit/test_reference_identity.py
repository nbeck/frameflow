"""reference_photo_id: the cache-safe reference Photo.id (ADR-0013, rule 2)."""

import re

import pytest

from frameflow.domain import reference_photo_id, split_photo_id

pytestmark = pytest.mark.unit

# Synthetic asset ID with the "/" and "+" a CloudKit record name can contain.
_ASSET = "AbC/dE+fGh0123456789abcdefgh"


def test_reference_photo_id_shape() -> None:
    photo_id = reference_photo_id("ck", "test-lib", _ASSET)

    assert re.fullmatch(r"ck-[0-9a-f]{64}", photo_id)
    assert "/" not in photo_id and "+" not in photo_id
    assert _ASSET not in photo_id


def test_reference_photo_id_known_vector() -> None:
    # sha256 of "ck\ntest-lib\nAbC/dE+fGh0123456789abcdefgh"
    assert reference_photo_id("ck", "test-lib", _ASSET) == (
        "ck-4e3706841235b0e6e748fc220ed53d94a8771ae158d7cdef54153a2b66aeaea5"
    )


def test_reference_photo_id_is_deterministic() -> None:
    assert reference_photo_id("ck", "test-lib", _ASSET) == reference_photo_id(
        "ck", "test-lib", _ASSET
    )


def test_reference_photo_id_is_scoped_by_library_and_provider() -> None:
    ids = {
        reference_photo_id("ck", "smiths", _ASSET),
        reference_photo_id("ck", "joneses", _ASSET),
        reference_photo_id("ss", "smiths", _ASSET),
    }

    assert len(ids) == 3


def test_split_photo_id_reads_reference_prefix() -> None:
    provider, body = split_photo_id(reference_photo_id("ck", "test-lib", _ASSET))

    assert provider == "ck"
    assert re.fullmatch(r"[0-9a-f]{64}", body)

# SPDX-License-Identifier: Apache-2.0
"""Shared pytest configuration for FrameFlow tests."""

from collections.abc import Callable
from pathlib import Path

import pytest
from PIL import Image

from frameflow.metadata import register_image_formats

HeicFactory = Callable[[Path, tuple[int, int]], Path]


def _write_heic(path: Path, size: tuple[int, int]) -> Path:
    """Encode a synthetic (generated, never personal) HEIC image at path."""

    register_image_formats()
    Image.new("RGB", size, color=(30, 120, 200)).save(path, format="HEIF")
    return path


@pytest.fixture
def make_heic() -> HeicFactory:
    """Return a factory that writes a valid synthetic HEIC file."""

    return _write_heic


@pytest.fixture
def make_header_damaged_heic() -> HeicFactory:
    """Return a factory for a HEIC whose metadata boxes are cut off.

    Only the leading `ftyp` box survives, so Pillow cannot identify the file.
    """

    def factory(path: Path, size: tuple[int, int]) -> Path:
        data = _write_heic(path, size).read_bytes()
        ftyp_length = int.from_bytes(data[0:4], "big")
        path.write_bytes(data[:ftyp_length])
        return path

    return factory


@pytest.fixture
def make_data_truncated_heic() -> HeicFactory:
    """Return a factory for a HEIC with intact metadata but cut-off image data.

    The file is cut halfway through the `mdat` box, so its header still reports
    dimensions while the pixel data cannot be decoded.
    """

    def factory(path: Path, size: tuple[int, int]) -> Path:
        data = _write_heic(path, size).read_bytes()
        mdat_offset = data.index(b"mdat")
        path.write_bytes(data[: mdat_offset + (len(data) - mdat_offset) // 2])
        return path

    return factory

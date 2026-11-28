"""Image format plugin registration."""

from pillow_heif import register_heif_opener


def register_image_formats() -> None:
    """Register Pillow plugins for formats Pillow cannot open natively (HEIC/HEIF).

    Safe to call more than once.
    """

    register_heif_opener()

"""Shared album link parsing (ADR-0014). Synthetic links only; the shape is Unverified."""

import pytest

from frameflow.security import LinkFormatError, ShareLink, parse_share_link
from frameflow.security.share_link import MAX_LINK_LENGTH

pytestmark = pytest.mark.unit

TOKEN = "LINKTOKENSYNTH0123456789abcd"  # noqa: S105 - synthetic
LINK = f"https://photos.icloud.com/shared/album/{TOKEN}"


@pytest.mark.parametrize(
    "text",
    [LINK, f"{LINK}/", f"  {LINK}\n", f"{LINK}#ignored", "HTTPS://PHOTOS.ICLOUD.COM" + LINK[25:]],
)
def test_parses_supported_shapes(text: str) -> None:
    link = parse_share_link(text)

    assert link == ShareLink(provider="ck", token=TOKEN)


def test_share_link_hides_token() -> None:
    link = parse_share_link(LINK)

    assert TOKEN not in repr(link)
    assert TOKEN not in str(link)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        f"http://photos.icloud.com/shared/album/{TOKEN}",
        f"https://photos.icloud.com.example.test/shared/album/{TOKEN}",
        f"https://example.test/shared/album/{TOKEN}",
        f"https://photos.icloud.com:443/shared/album/{TOKEN}",
        f"https://photos.icloud.com:notaport/shared/album/{TOKEN}",
        f"https://photos.icloud.com/shared/album/{TOKEN}?x=1",
        f"https://photos.icloud.com/shared/album/{TOKEN}?",
        f"https://user:pw@photos.icloud.com/shared/album/{TOKEN}",
        f"https://photos.icloud.com/shared/album/{TOKEN[:4]} {TOKEN[4:]}",
        f"https://photos.icloud.com/shared/album/{TOKEN}\x00",
        "https://photos.icloud.com/shared/album/short",
        f"https://photos.icloud.com/shared/album/{'a' * 129}",
        f"https://photos.icloud.com/shared/album/{TOKEN}/extra",
        f"https://photos.icloud.com/shared/album/{TOKEN[:-1]}!",
        f"https://photos.icloud.com/{TOKEN}",
        "https://photos.icloud.com/shared/album/" + "a" * MAX_LINK_LENGTH,
        f"photos.icloud.com/shared/album/{TOKEN}",
    ],
)
def test_rejects_unsupported_links_without_echo(text: str) -> None:
    with pytest.raises(LinkFormatError, match="not a supported") as info:
        parse_share_link(text)

    assert info.value.__cause__ is None
    if text.strip():
        assert text.strip() not in str(info.value)
    assert "LINKTOKENSYNTH" not in str(info.value)


@pytest.mark.parametrize(
    "text",
    [
        "https://www.icloud.com/sharedalbum/#B0SYNTHETIC",
        "https://www.icloud.com/sharedalbum/",
        "https://icloud.com/SharedStreams/SYNTHETIC",
    ],
)
def test_rejects_legacy_links(text: str) -> None:
    with pytest.raises(LinkFormatError, match="Public Website") as caught:
        parse_share_link(text)
    assert "SYNTHETIC" not in str(caught.value)
    assert text not in str(caught.value)
    assert "new shared album" in str(caught.value)
    assert "Add to Shared Album" in str(caught.value)
    assert "copy a fresh link" not in str(caught.value)

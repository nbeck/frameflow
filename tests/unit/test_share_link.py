"""Shared album link parsing (ADR-0013, ADR-0014). Synthetic links only."""

import pytest

from frameflow.providers import SharedStreamsProvider
from frameflow.security import LinkFormatError, ShareLink, parse_share_link
from frameflow.security.share_link import MAX_LINK_LENGTH

pytestmark = pytest.mark.unit

TOKEN = "LINKTOKENSYNTH0123456789abcd"  # noqa: S105 - synthetic
LINK = f"https://photos.icloud.com/shared/album/{TOKEN}"

# Legacy tokens in the real shape: long with one underscore, and one short each of A and B.
SS_TOKEN = "B0" + "SYNTHETICTOKEN" * 4 + "SYNTH" + "_" + "SYNTHETICTOKEN"
SS_TOKEN_A = "A1SYNTHTOKEN"  # noqa: S105 - synthetic
SS_TOKEN_B = "b0SYNTHTOKEN"  # noqa: S105 - synthetic
SS_LINK = f"https://www.icloud.com/sharedalbum/#{SS_TOKEN}"
LEGACY_MESSAGE = (
    "This looks like an older iCloud shared album link, but the album code after # is missing "
    "or not valid. Copy the full link again."
)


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


@pytest.mark.parametrize("token", [SS_TOKEN, SS_TOKEN_A, SS_TOKEN_B, "A1_SYNTHTOKEN"])
@pytest.mark.parametrize(
    "shape",
    [
        "https://www.icloud.com/sharedalbum/#{}",
        "https://www.icloud.com/sharedalbum#{}",
        "https://icloud.com/sharedalbum/#{}",
        "https://icloud.com/sharedalbum#{}",
        "  https://www.icloud.com/sharedalbum/#{}\n",
        "HTTPS://WWW.ICLOUD.COM/sharedalbum/#{}",
    ],
)
def test_parses_legacy_links_with_the_whole_fragment_as_the_token(shape: str, token: str) -> None:
    link = parse_share_link(shape.format(token))

    assert link == ShareLink(provider="ss", token=token)
    # One token rule: what the parser stores always builds a provider.
    assert SharedStreamsProvider("lib-synth", link.token).provider == "ss"


def test_legacy_share_link_hides_token() -> None:
    link = parse_share_link(SS_LINK)

    assert "SYNTH" not in repr(link)
    assert "SYNTH" not in str(link)
    assert str(link) == "ShareLink(provider='ss')"


@pytest.mark.parametrize(
    "text",
    [
        f"http://www.icloud.com/sharedalbum/#{SS_TOKEN}",
        f"https://www.icloud.com:443/sharedalbum/#{SS_TOKEN}",
        f"https://www.icloud.com:8443/sharedalbum/#{SS_TOKEN}",
        f"https://user@www.icloud.com/sharedalbum/#{SS_TOKEN}",
        f"https://user:pw@www.icloud.com/sharedalbum/#{SS_TOKEN}",
        f"https://www.icloud.com@example.test/sharedalbum/#{SS_TOKEN}",
        f"https://www.icloud.com/sharedalbum/?x=1#{SS_TOKEN}",
        f"https://www.icloud.com/sharedalbum/?#{SS_TOKEN}",
        f"https://www.icloud.com/sharedalbum/#{SS_TOKEN}?x=1",
        f"https://www.icloud.com/en-us/sharedalbum/#{SS_TOKEN}",
        f"https://www.icloud.com/sharedalbum/en-us/#{SS_TOKEN}",
        f"https://www.icloud.com//sharedalbum/#{SS_TOKEN}",
        f"https://www.icloud.com/SharedAlbum/#{SS_TOKEN}",
        f"https://www.icloud.com/sharedstreams/#{SS_TOKEN}",
        f"https://www.icloud.com/{SS_TOKEN}/sharedstreams/webstream",
        f"https://p01-sharedstreams.icloud.com/{SS_TOKEN}/sharedstreams/webstream",
        f"https://share.icloud.com/sharedalbum/#{SS_TOKEN}",
        f"https://photos.icloud.com/sharedalbum/#{SS_TOKEN}",
        f"https://www.icloud.com.example.test/sharedalbum/#{SS_TOKEN}",
        f"https://example.test/sharedalbum/#{SS_TOKEN}",
        f"www.icloud.com/sharedalbum/#{SS_TOKEN}",
        f"#{SS_TOKEN}",
        SS_TOKEN,
    ],
)
def test_rejects_legacy_links_outside_the_two_accepted_forms(text: str) -> None:
    with pytest.raises(LinkFormatError) as info:
        parse_share_link(text)

    assert str(info.value) == "not a supported iCloud shared album link"
    assert info.value.__cause__ is None
    assert "SYNTH" not in repr(info.value)


@pytest.mark.parametrize(
    "fragment",
    [
        None,  # no "#" at all
        "",
        f"{SS_TOKEN};SYNTHPHOTOGUID",  # a link to one photo
        f"{SS_TOKEN};",
        "B0SYNTHTO",  # 9 characters
        "B0" + "S" * 127,  # 129 characters
        "00SYNTHTOKEN",  # first character is a digit
        "_0SYNTHTOKEN",
        "B0SYNTH-TOKEN",
        "B0SYNTH.TOKEN",
        "B0SYNTH%5FTOKEN",
        f"{SS_TOKEN}#again",
        f"{SS_TOKEN}/",
        f"/{SS_TOKEN}",
        "A_SYNTHTOKEN",  # partition character is not base62 (A: character 2)
        "B_0SYNTHTOKEN",  # (other first characters: characters 2 and 3)
        "B0_SYNTHTOKEN",
        "B0SYNTHTOK\u00c9N",
        "B0SYNTHTOKEN\u0663",  # a digit, but not 0-9
    ],
)
@pytest.mark.parametrize("path", ["/sharedalbum/", "/sharedalbum"])
def test_rejects_a_malformed_legacy_link_with_one_fixed_message(
    path: str, fragment: str | None
) -> None:
    text = f"https://www.icloud.com{path}" + ("" if fragment is None else f"#{fragment}")

    with pytest.raises(LinkFormatError) as info:
        parse_share_link(text)

    assert str(info.value) == LEGACY_MESSAGE
    assert info.value.__cause__ is None
    assert "SYNTH" not in repr(info.value)
    assert "Upgrade Album" not in str(info.value)


@pytest.mark.parametrize("token", ["A_SYNTHTOKEN", "B_0SYNTHTOKEN", "B0_SYNTHTOKEN", "B0SYNTHTO"])
def test_a_token_the_parser_refuses_builds_no_provider(token: str) -> None:
    with pytest.raises(ValueError, match="not a legacy shared album token") as info:
        SharedStreamsProvider("lib-synth", token)

    assert "SYNTH" not in str(info.value)

"""Provider interfaces."""

from collections.abc import Iterable
from typing import Protocol

from .models import FileCandidate, ReferenceListing, ReferenceState


class FileProvider(Protocol):
    """Interface implemented by all photo providers."""

    def discover(self) -> Iterable[FileCandidate]:
        """Return discovered photo candidates."""


class ReferenceProvider(Protocol):
    """A provider whose originals FrameFlow never stores (ADR-0013, ADR-0014).

    One instance serves one library. Calls are synchronous, like FileProvider.
    """

    provider: str  # short fixed name: "ck" (OS 27 CloudKit share links), "ss" (legacy albums)

    def list_changes(self, state: ReferenceState) -> ReferenceListing:
        """Return what changed since state (a full listing when state has no sync token)."""

    def fetch_rendition(
        self, provider_asset_id: str, *, rendition_checksum: str | None = None
    ) -> bytes:
        """Return one display rendition's bytes, in memory. Never written to disk.

        rendition_checksum is the checksum stored for the photo at its last listing. "ss"
        needs it to pick the rendition without listing the album again; "ck" ignores it.
        """


class ReferenceProviderError(Exception):
    """Base error of a reference provider.

    The message is fixed text plus the HTTP status and the provider's error code. It never
    holds a URL, a token, a response body or a raw provider asset ID (ADR-0014, "Redacted in
    errors").
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        server_error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.server_error_code = server_error_code


class LinkRevoked(ReferenceProviderError):  # noqa: N818 - names fixed by the RM3 roadmap
    """The link is off, the album was deleted, or the album now requires a login."""


class ProviderUnavailable(ReferenceProviderError):  # noqa: N818 - names fixed by the RM3 roadmap
    """5xx, network error, timeout, refused host, or a response of unexpected shape."""


class Throttled(ReferenceProviderError):  # noqa: N818 - names fixed by the RM3 roadmap
    """The provider asked FrameFlow to wait. Never retry before retry_after seconds."""

    def __init__(
        self,
        message: str,
        *,
        retry_after: float,
        status: int | None = None,
        server_error_code: str | None = None,
    ) -> None:
        super().__init__(message, status=status, server_error_code=server_error_code)
        self.retry_after = retry_after


class TokenExpired(ReferenceProviderError):  # noqa: N818 - names fixed by the RM3 roadmap
    """The anonymous access token was refused again after one renewal."""


class RenditionGone(ReferenceProviderError):  # noqa: N818 - names fixed by the RM3 roadmap
    """The rendition is gone after one re-lookup, or the photo left the album."""

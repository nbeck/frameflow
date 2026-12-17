"""FrameFlow storage package."""

from .apple_pause import ApplePauseStore
from .database import (
    BUSY_TIMEOUT_SECONDS,
    DatabaseUnavailableError,
    initialize_database,
    open_existing,
)
from .displays import (
    DisplayChangedError,
    DisplayExistsError,
    DisplayRepository,
    DisplayRow,
    NoSuchLibraryError,
)
from .libraries import (
    LibraryExistsError,
    LibraryLimitError,
    LibraryRepository,
    LinkChangedError,
    RemovalCounts,
)
from .migrations import get_schema_version, set_schema_version
from .photos import (
    PhotoConflictError,
    PhotoRepository,
    ReferenceApplyOutcome,
    ReferenceApplyResult,
    ReferencePhotoValues,
    ReferenceRow,
)
from .schema import DEFAULT_LIBRARY_ID

__all__ = [
    "BUSY_TIMEOUT_SECONDS",
    "DEFAULT_LIBRARY_ID",
    "ApplePauseStore",
    "DatabaseUnavailableError",
    "DisplayChangedError",
    "DisplayExistsError",
    "DisplayRepository",
    "DisplayRow",
    "LibraryExistsError",
    "LibraryLimitError",
    "LibraryRepository",
    "LinkChangedError",
    "NoSuchLibraryError",
    "PhotoConflictError",
    "PhotoRepository",
    "ReferenceApplyOutcome",
    "ReferenceApplyResult",
    "ReferencePhotoValues",
    "ReferenceRow",
    "RemovalCounts",
    "get_schema_version",
    "initialize_database",
    "open_existing",
    "set_schema_version",
]

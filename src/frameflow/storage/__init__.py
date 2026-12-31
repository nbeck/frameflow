"""FrameFlow storage package."""

from .apple_pause import ApplePauseStore
from .database import (
    BUSY_TIMEOUT_SECONDS,
    DatabaseUnavailableError,
    initialize_database,
    open_existing,
    open_read_only,
    write_probe_error,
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
from .migrations import get_schema_version, set_schema_version, write_backup
from .photos import (
    PhotoConflictError,
    PhotoRepository,
    ReferenceApplyOutcome,
    ReferenceApplyResult,
    ReferencePhotoValues,
    ReferenceRow,
)
from .schema import DEFAULT_LIBRARY_ID
from .transactions import ServerConnection, rollback_if_open, write_transaction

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
    "ServerConnection",
    "get_schema_version",
    "initialize_database",
    "open_existing",
    "open_read_only",
    "rollback_if_open",
    "set_schema_version",
    "write_backup",
    "write_probe_error",
    "write_transaction",
]

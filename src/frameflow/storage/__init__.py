"""FrameFlow storage package."""

from .database import initialize_database
from .libraries import LibraryExistsError, LibraryRepository
from .migrations import get_schema_version, set_schema_version
from .photos import PhotoConflictError, PhotoRepository
from .schema import DEFAULT_LIBRARY_ID

__all__ = [
    "DEFAULT_LIBRARY_ID",
    "LibraryExistsError",
    "LibraryRepository",
    "PhotoConflictError",
    "PhotoRepository",
    "get_schema_version",
    "initialize_database",
    "set_schema_version",
]

"""SQLite schema definitions for FrameFlow."""

SCHEMA_VERSION = 11

# source_path is NULL for a detached photo: one whose path now holds different content but
# that keeps its ID and display history until its content reappears (ADR-0012).
# provider_asset_id is the reference provider's stable asset ID, NULL for local rows
# (ADR-0013). rendition_checksum and change_tag (v8) are the provider's change signals for a
# reference row, NULL for local rows: when either changes, the display JPEG is re-rendered
# (ADR-0013, rule 3). Reference rows store the photo's date in modified_at. Columns added by
# ALTER TABLE come last, in the order their steps append them. photo_key holds Photo.id: the
# SHA-256 of the file for a local row (ADR-0012), the provider-scoped ID for a reference row
# (ADR-0013). It was named content_hash until v11 (#146).
PHOTOS_TABLE_COLUMNS = """
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    library_id TEXT NOT NULL,
    source_path TEXT UNIQUE,
    photo_key TEXT NOT NULL UNIQUE,
    file_size INTEGER NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    image_format TEXT NOT NULL,
    modified_at TEXT NOT NULL,
    available INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    provider_asset_id TEXT,
    rendition_checksum TEXT,
    change_tag TEXT
"""

PHOTOS_INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_photos_library_id
ON photos(library_id);

CREATE INDEX IF NOT EXISTS idx_photos_photo_key
ON photos(photo_key);
"""

# Reference rows are matched by (library_id, provider_asset_id) (ADR-0013, rule 4). Local rows
# have no provider asset ID and are left out of the index.
PHOTOS_PROVIDER_ASSET_INDEX_SQL = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_photos_library_provider_asset
ON photos(library_id, provider_asset_id)
WHERE provider_asset_id IS NOT NULL
"""

# Libraries, reference-library displays and the global Apple pause (ADR-0014). Portable SQL
# only: no BLOB, JSON or regex types. link_token_enc is base64 text. The library ID's slug
# format is checked in Python (frameflow.domain.models.Library). displays.token_ciphertext (v10)
# is the display token encrypted under FRAMEFLOW_LINK_KEY with AAD display:<display_id>, base64
# text, NULL for a display whose URL is not stored (ADR-0015); it is appended last, as its
# ALTER TABLE step adds it.
LIBRARIES_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS libraries (
    id TEXT NOT NULL PRIMARY KEY,
    name TEXT NOT NULL,
    provider TEXT NOT NULL CHECK (provider IN ('local', 'ck', 'ss')),
    link_token_enc TEXT,
    provider_state TEXT,
    status TEXT NOT NULL DEFAULT 'ok'
        CHECK (status IN ('ok', 'degraded', 'revoked', 'throttled')),
    status_detail TEXT,
    throttled_until TEXT,
    last_synced_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS displays (
    display_id TEXT NOT NULL PRIMARY KEY,
    library_id TEXT NOT NULL,
    token_sha256 TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    token_ciphertext TEXT,
    FOREIGN KEY(library_id) REFERENCES libraries(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_displays_library_id
ON displays(library_id);

CREATE TABLE IF NOT EXISTS apple_pause (
    id INTEGER NOT NULL PRIMARY KEY CHECK (id = 1),
    paused_until TEXT NOT NULL,
    reason TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

# Selection reads each photo's latest display for one client (v9, #163). The index covers that
# query, so it is answered from the index alone; client_name leads, so it also serves every
# lookup the v8 idx_photo_history_client_name did, and that index is dropped.
HISTORY_LOOKUP_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_photo_history_client_photo_time
ON photo_history(client_name, photo_id, displayed_at)
"""

DEFAULT_LIBRARY_ID = "default"

# Inserts the local library once; a no-op when the row already exists.
DEFAULT_LIBRARY_SQL = """
INSERT INTO libraries (id, name, provider)
SELECT 'default', 'Default', 'local'
WHERE NOT EXISTS (SELECT 1 FROM libraries WHERE id = 'default')
"""

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_version (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    version INTEGER NOT NULL
);

{photos_table}

CREATE TABLE IF NOT EXISTS photo_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    photo_id TEXT NOT NULL,
    displayed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    client_name TEXT NOT NULL,
    FOREIGN KEY(photo_id) REFERENCES photos(photo_key) ON DELETE CASCADE
);

{photos_indexes}

{photos_provider_asset_index};

CREATE INDEX IF NOT EXISTS idx_photo_history_photo_id
ON photo_history(photo_id);

CREATE INDEX IF NOT EXISTS idx_photo_history_displayed_at
ON photo_history(displayed_at);

{history_lookup_index};

{libraries_tables}

{default_library};
""".format(
    photos_table=f"CREATE TABLE IF NOT EXISTS photos ({PHOTOS_TABLE_COLUMNS});",
    photos_indexes=PHOTOS_INDEXES_SQL,
    photos_provider_asset_index=PHOTOS_PROVIDER_ASSET_INDEX_SQL.strip(),
    history_lookup_index=HISTORY_LOOKUP_INDEX_SQL.strip(),
    libraries_tables=LIBRARIES_TABLES_SQL,
    default_library=DEFAULT_LIBRARY_SQL.strip(),
)

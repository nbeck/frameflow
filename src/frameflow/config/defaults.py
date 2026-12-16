"""Default configuration values for FrameFlow."""

DEFAULT_ENVIRONMENT = "development"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000

DEFAULT_LOG_LEVEL = "INFO"

DEFAULT_DATABASE_PATH = "data/frameflow.db"
DEFAULT_PHOTO_LIBRARY = "photos"

DEFAULT_GENERATED_PATH = "data/generated"
DEFAULT_DISPLAY_MAX_EDGE = 1920
# #177. A display that asks again within this many seconds gets the same photo (DAKboard asks
# twice per refresh). 0 turns it off.
DEFAULT_DISPLAY_REPEAT_SECONDS = 10

DEFAULT_SYNC_ENABLED = False
DEFAULT_SYNC_INTERVAL_SECONDS = 300

DEFAULT_AUTH_DISABLED = False

# ADR-0014. Counts reference libraries only; 0 blocks adding any (RM7 gives 0 its full
# kill-switch meaning).
DEFAULT_MAX_REFERENCE_LIBRARIES = 10

# ADR-0014, RM5c. The reference sync worker ships off; the interval is checked by
# loader.validate_reference_sync_settings, never by pydantic, whose errors echo the value.
DEFAULT_REFERENCE_SYNC_ENABLED = False
DEFAULT_REFERENCE_SYNC_INTERVAL_SECONDS = 3600
MIN_REFERENCE_SYNC_INTERVAL_SECONDS = 900

# ADR-0014, RM7a. Apple requests allowed in any sliding hour, counting sync and display fetches
# alike. Checked by loader.validate_reference_budget_settings (at least 1), never by pydantic.
DEFAULT_APPLE_BUDGET_PER_LIBRARY_PER_HOUR = 120
DEFAULT_APPLE_BUDGET_PER_HOUR = 600
MIN_APPLE_BUDGET = 1

# ADR-0014, RM6b. Per-library cap on cached display JPEGs of reference libraries; the least
# recently served files are evicted after each store. Local libraries are never evicted.
DEFAULT_REFERENCE_CACHE_MAX_MB = 1024

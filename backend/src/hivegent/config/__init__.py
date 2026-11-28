"""Configuration settings for the hivegent application.

Only the names that many modules import are re-exported, the settings
sections live in the submodules.
`settings` and `model_settings` are built on first access, so importing the
package validates nothing and a module reading only the model settings never
requires the secrets of the rest.
"""

from .common import ADMIN_ROLE, API_PREFIX, API_VERSION, reveal
from .ids import parse_uuid, sanitize_document_path, sanitize_group_id, sanitize_user_id
from .models import ModelSettings
from .root import Settings

__all__ = [
    "ADMIN_ROLE",
    "API_PREFIX",
    "API_VERSION",
    "ModelSettings",
    "Settings",
    "model_settings",
    "parse_uuid",
    "reveal",
    "sanitize_document_path",
    "sanitize_group_id",
    "sanitize_user_id",
    "settings",
]

settings: Settings
"""Every section, built on first access."""

model_settings: ModelSettings
"""The sections deciding which models load, built on first access.

Every reader of these sections reads them here rather than from `settings`,
which holds them only to validate the configuration as a whole, so `hivegent
fetch` runs on them alone.
"""


def __getattr__(name: str) -> ModelSettings:
    """Build `settings` or `model_settings` on first access, then keep it as a plain attribute."""
    match name:
        case "settings":
            value = Settings()
        case "model_settings":
            value = ModelSettings()
        case _:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    globals()[name] = value

    return value

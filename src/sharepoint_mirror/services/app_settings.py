"""Settings stored in the database, edited on Admin > Settings.

At startup every setting in SETTING_DEFINITIONS that has no row yet is seeded from the app
config (defaults, then config.ini); from then on the row wins over config.ini. A save bumps
a version number, and every process (the web workers and the sync worker) reloads the rows
when it sees a new version, so a change applies without a restart. The same machinery as
clara-ingest's.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from flask import Flask, current_app

from sharepoint_mirror.db import get_db, transaction
from sharepoint_mirror.settings_meta import SETTING_DEFINITIONS

VERSION_KEY = "settings_version"
SEEDED_BY = "config.ini"


@dataclass(frozen=True)
class StoredSetting:
    key: str
    value: str
    updated_at: str
    updated_by: str


def stored_settings() -> dict[str, StoredSetting]:
    rows = get_db().execute("SELECT key, value, updated_at, updated_by FROM app_setting")
    return {str(k): StoredSetting(str(k), str(v), str(at), str(by)) for k, v, at, by in rows}


def to_text(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return "" if value is None else str(value)


def typed(key: str, text: str) -> object:
    value_type = SETTING_DEFINITIONS[key]["value_type"]
    if value_type == "int":
        return int(text)
    if value_type == "bool":
        return text.lower() in ("true", "1", "yes", "on")
    return text


def seed_settings(app: Flask) -> None:
    """Store the current config value of every setting that has no row yet."""
    now = datetime.now(UTC).isoformat()
    with transaction() as cursor:
        cursor.executemany(
            "INSERT OR IGNORE INTO app_setting (key, value, updated_at, updated_by) "
            "VALUES (?, ?, ?, ?)",
            [(key, to_text(app.config.get(key)), now, SEEDED_BY) for key in SETTING_DEFINITIONS],
        )


def current_version() -> str:
    row = get_db().execute("SELECT value FROM db_metadata WHERE key = ?", (VERSION_KEY,)).fetchone()
    return str(row[0]) if row else "0"


def load_settings(app: Flask) -> None:
    """Overlay the stored settings onto the app config."""
    for key, setting in stored_settings().items():
        if key in SETTING_DEFINITIONS:
            app.config[key] = typed(key, setting.value)
    app.config["SETTINGS_VERSION_LOADED"] = current_version()


def refresh_if_changed(app: Flask) -> bool:
    """Reload the stored settings if any were saved since this process last loaded them."""
    if current_version() == app.config.get("SETTINGS_VERSION_LOADED"):
        return False
    load_settings(app)
    return True


def bump_version() -> None:
    """Tell every process that stored configuration changed (settings, sources)."""
    with transaction() as cursor:
        cursor.execute(
            "INSERT INTO db_metadata (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (VERSION_KEY, datetime.now(UTC).isoformat()),
        )


class InvalidSetting(ValueError):
    def __init__(self, key: str, message: str) -> None:
        super().__init__(f"{key}: {message}")
        self.key = key


def validate(key: str, text: str) -> str:
    """The value to store for ``key``, or InvalidSetting."""
    meta = SETTING_DEFINITIONS[key]
    value_type = meta["value_type"]
    if value_type == "bool":
        return "true" if text.lower() in ("true", "1", "yes", "on") else "false"
    text = text.strip()
    if value_type == "int":
        try:
            number = int(text)
        except ValueError:
            raise InvalidSetting(key, "must be a whole number") from None
        if number < meta.get("min", 0):
            raise InvalidSetting(key, f"must be at least {meta.get('min', 0)}")
        return str(number)
    if value_type == "choice" and text not in meta["choices"]:
        raise InvalidSetting(key, f"must be one of {', '.join(meta['choices'])}")
    if key in ("ADMIN_GROUP", "SUPPORT_GROUP") and not text:
        raise InvalidSetting(key, "cannot be empty")
    return text


def save_settings(form: dict[str, str], user: str) -> list[str]:
    """Validate and store the submitted settings; returns the keys that changed.

    Nothing is stored unless every value is valid. A bool missing from the form is false
    (an unticked checkbox submits nothing); a blank secret keeps the stored value.
    """
    stored = stored_settings()
    changes: dict[str, str] = {}
    for key, meta in SETTING_DEFINITIONS.items():
        if meta["value_type"] == "bool":
            text = form.get(key, "false")
        elif key not in form or (meta["value_type"] == "secret" and not form[key].strip()):
            continue
        else:
            text = form[key]
        value = validate(key, text)
        current = stored.get(key)
        if current is None or current.value != value:
            changes[key] = value
    if not changes:
        return []
    now = datetime.now(UTC).isoformat()
    with transaction() as cursor:
        cursor.executemany(
            "INSERT INTO app_setting (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at, updated_by = excluded.updated_by",
            [(key, value, now, user) for key, value in changes.items()],
        )
    bump_version()
    app = current_app._get_current_object()  # ty: ignore[unresolved-attribute]
    load_settings(app)
    return sorted(changes)

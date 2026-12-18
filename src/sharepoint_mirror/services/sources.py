"""Sources and credentials: validation for Admin > Sources, and the seeding from config.ini.

A source's settings are a JSON object; which keys it has depends on its kind:

- sharepoint: site_hostname, site_path, library (blank: every library), include_paths and
  path_patterns (one per line), include_extensions and exclude_extensions (comma-separated),
  metadata_only.
- folder: folder (a directory under SOURCES_ROOT), include_extensions,
  exclude_extensions, path_patterns.

The first start after migration 010 turns config.ini's [sharepoint] site and credentials
and its [sync] filters into the credential "Hearing care" and the source `hearing-care`
(the key clara-ingest's hearing-care defaults are filed under), and gives it every drive.
After that config.ini's SharePoint and filter keys are not read.
"""

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from flask import Flask, current_app

from sharepoint_mirror.db import get_db, transaction
from sharepoint_mirror.models.credential import Credential
from sharepoint_mirror.models.source import KIND_FOLDER, KIND_SHAREPOINT, KINDS, Source

log = logging.getLogger(__name__)

KEY_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
KEY_MAX = 40
SEEDED_FLAG = "sources_seeded"
SEEDED_BY = "config.ini"

# The source config.ini's SharePoint site becomes; clara-ingest knows it by this key.
LEGACY_SOURCE_KEY = "hearing-care"
LEGACY_SOURCE_NAME = "Hearing care SharePoint"
LEGACY_CREDENTIAL_NAME = "Hearing care"

FILTER_KEYS = ("include_extensions", "exclude_extensions", "include_paths", "path_patterns")
SHAREPOINT_TEXT_KEYS = ("site_hostname", "site_path", "library", *FILTER_KEYS)
FOLDER_TEXT_KEYS = ("folder", "include_extensions", "exclude_extensions", "path_patterns")


class SourceError(ValueError):
    """An edit that cannot be made, with the reason to show."""


# --- credentials ---------------------------------------------------------------------------


def save_credential(credential: Credential | None, form: dict[str, str], user: str) -> Credential:
    """Create (``credential`` None) or update a credential from the form; a blank secret
    keeps the stored one."""
    name = form.get("name", "").strip()
    tenant_id = form.get("tenant_id", "").strip()
    client_id = form.get("client_id", "").strip()
    secret = form.get("client_secret", "").strip()
    if not name:
        raise SourceError("A credential needs a name.")
    if not tenant_id or not client_id:
        raise SourceError("A credential needs the tenant id and the client id.")
    other = Credential.get_by_name(name)
    if other is not None and (credential is None or other.id != credential.id):
        raise SourceError(f"Another credential is already named {name}.")
    if credential is None:
        if not secret:
            raise SourceError("A new credential needs its client secret.")
        return Credential.create(name, tenant_id, client_id, secret, user)
    return credential.update(name, tenant_id, client_id, secret or None, user)


def delete_credential(credential: Credential) -> None:
    used = credential.source_count()
    if used:
        raise SourceError(f"{used} source(s) sign in with {credential.name}: change them first.")
    credential.delete()


# --- sources ---------------------------------------------------------------------------------


def sources_root() -> Path:
    return Path(current_app.config["SOURCES_ROOT"])


def folder_path(source: Source) -> Path:
    """The directory a folder source reads."""
    return sources_root() / source.setting("folder")


def clean_folder(text: str) -> str:
    """A folder setting: a relative path that stays under SOURCES_ROOT."""
    folder = text.strip().strip("/")
    if not folder:
        raise SourceError("A folder source needs its folder, under the sources root.")
    parts = Path(folder).parts
    if any(p in ("..", ".") for p in parts) or Path(folder).is_absolute():
        raise SourceError("The folder must be a path under the sources root, without '..'.")
    root = sources_root().resolve()
    if not (root / folder).resolve().is_relative_to(root):
        raise SourceError("The folder must be under the sources root.")
    return folder


@dataclass
class SourceForm:
    name: str
    settings: dict
    credential_id: int | None
    enabled: bool


def clean_source_form(kind: str, form: dict[str, str]) -> SourceForm:
    """The values to store for a source of ``kind`` from the submitted form."""
    if kind not in KINDS:
        raise SourceError(f"Unknown kind of source: {kind}.")
    name = form.get("name", "").strip()
    if not name:
        raise SourceError("A source needs a name.")
    enabled = form.get("enabled") in ("1", "true", "on")
    if kind == KIND_SHAREPOINT:
        settings: dict = {k: form.get(k, "").strip() for k in SHAREPOINT_TEXT_KEYS}
        settings["metadata_only"] = form.get("metadata_only") in ("1", "true", "on")
        if not settings["site_hostname"] or not settings["site_path"]:
            raise SourceError("A SharePoint source needs the site host name and site path.")
        if settings["metadata_only"] and current_app.config.get("SYNC_VERIFY_QUICKXOR_HASH"):
            raise SourceError("Metadata only cannot be used while SYNC_VERIFY_QUICKXOR_HASH is on.")
        try:
            credential_id = int(form.get("credential_id", ""))
        except ValueError:
            raise SourceError("A SharePoint source needs a credential.") from None
        if Credential.get_by_id(credential_id) is None:
            raise SourceError("Unknown credential.")
        return SourceForm(name, settings, credential_id, enabled)
    settings = {k: form.get(k, "").strip() for k in FOLDER_TEXT_KEYS}
    settings["folder"] = clean_folder(settings["folder"])
    return SourceForm(name, settings, None, enabled)


def create_source(kind: str, key: str, form: dict[str, str], user: str) -> Source:
    key = key.strip()
    if not KEY_PATTERN.fullmatch(key) or len(key) > KEY_MAX:
        raise SourceError(
            "The key must be lower-case letters and digits in words joined by hyphens "
            f"(such as hi-qms), at most {KEY_MAX} characters."
        )
    if Source.get_by_key(key) is not None:
        raise SourceError(f"A source with the key {key} exists already.")
    cleaned = clean_source_form(kind, form)
    return Source.create(
        key, kind, cleaned.name, cleaned.settings, user, cleaned.credential_id, cleaned.enabled
    )


def update_source(source: Source, form: dict[str, str], user: str) -> Source:
    cleaned = clean_source_form(source.kind, form)
    return source.update(
        cleaned.name, cleaned.settings, cleaned.credential_id, cleaned.enabled, user
    )


def delete_source(source: Source) -> None:
    """Delete a source that never brought in a document (disable one that did)."""
    if source.drive_ids():
        raise SourceError(f"{source.name} has synced documents: disable it instead.")
    with transaction() as cursor:
        cursor.execute("DELETE FROM source WHERE id = ?", (source.id,))


# --- the SharePoint client of a source ---------------------------------------------------------


def client_for(source: Source):
    """A Graph client for a SharePoint source, signed in with its credential."""
    from sharepoint_mirror.services.sharepoint import SharePointClient

    credential = Credential.get_by_id(source.credential_id) if source.credential_id else None
    if credential is None:
        raise SourceError(f"{source.name} has no credential.")
    return SharePointClient(
        tenant_id=credential.tenant_id,
        client_id=credential.client_id,
        client_secret=credential.client_secret,
        site_hostname=source.setting("site_hostname"),
        site_path=source.setting("site_path"),
    )


# --- seeding from config.ini ---------------------------------------------------------------------


def seed_from_config(app: Flask) -> Source | None:
    """Once: turn config.ini's SharePoint site into the first source; returns it (None when
    already done, or when config.ini names no site)."""
    db = get_db()
    if db.execute("SELECT 1 FROM db_metadata WHERE key = ?", (SEEDED_FLAG,)).fetchone():
        return None
    config = app.config
    created: Source | None = None
    if config.get("SHAREPOINT_SITE_HOSTNAME") and Source.count() == 0:
        credential_id = None
        if config.get("SHAREPOINT_TENANT_ID") and config.get("SHAREPOINT_CLIENT_ID"):
            existing = Credential.get_by_name(LEGACY_CREDENTIAL_NAME)
            credential = existing or Credential.create(
                LEGACY_CREDENTIAL_NAME,
                config["SHAREPOINT_TENANT_ID"],
                config["SHAREPOINT_CLIENT_ID"],
                config.get("SHAREPOINT_CLIENT_SECRET", ""),
                SEEDED_BY,
            )
            credential_id = credential.id
        settings = {
            "site_hostname": config.get("SHAREPOINT_SITE_HOSTNAME", ""),
            "site_path": config.get("SHAREPOINT_SITE_PATH", ""),
            "library": config.get("SHAREPOINT_LIBRARY_NAME", ""),
            "include_extensions": config.get("SYNC_INCLUDE_EXTENSIONS", ""),
            "exclude_extensions": config.get("SYNC_EXCLUDE_EXTENSIONS", ""),
            "include_paths": config.get("SYNC_INCLUDE_PATHS", ""),
            "path_patterns": config.get("SYNC_PATH_PATTERNS", ""),
            "metadata_only": bool(config.get("SYNC_METADATA_ONLY", False)),
        }
        created = Source.create(
            LEGACY_SOURCE_KEY,
            KIND_SHAREPOINT,
            LEGACY_SOURCE_NAME,
            settings,
            SEEDED_BY,
            credential_id,
        )
        log.info("Created source %s from config.ini", LEGACY_SOURCE_KEY)
    with transaction() as cursor:
        if created is not None:
            cursor.execute("UPDATE drive SET source_id = ? WHERE source_id IS NULL", (created.id,))
        cursor.execute(
            "INSERT INTO db_metadata (key, value) VALUES (?, ?)",
            (SEEDED_FLAG, datetime.now(UTC).isoformat()),
        )
    return created


def describe(source: Source) -> str:
    """One line saying where a source reads from."""
    if source.kind == KIND_FOLDER:
        return f"{source.setting('folder')} under the sources root"
    where = f"{source.setting('site_hostname')}{source.setting('site_path')}"
    library = source.setting("library")
    return f"{where}, library {library}" if library else f"{where}, every library"

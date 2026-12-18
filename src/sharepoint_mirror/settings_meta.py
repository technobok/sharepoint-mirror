"""The settings an admin can change on Admin > Settings, by config key.

Each has a category (a heading on the page), a type, and a description. Paths, the
Gatekeeper connection, server and proxy options stay in config.ini: they are needed before
the database is open, or by Docker.
"""

CATEGORY_LABELS: dict[str, str] = {
    "access": "Access",
    "schedule": "Schedule",
    "downloads": "Downloads",
}

# value_type: str | int | bool | choice (needs "choices") | secret (never shown; blank keeps it)
SETTING_DEFINITIONS: dict[str, dict] = {
    "ADMIN_GROUP": {
        "category": "access",
        "value_type": "str",
        "description": "Gatekeeper group for admins: settings, SQL and starting syncs",
    },
    "SUPPORT_GROUP": {
        "category": "access",
        "value_type": "str",
        "description": "Gatekeeper group that may browse the documents and the sync history. "
        "Only this group and the admins can use SharePoint Mirror.",
    },
    "SYNC_INTERVAL": {
        "category": "schedule",
        "value_type": "int",
        "min": 60,
        "description": "Seconds between the worker's syncs",
    },
    "METADATA_REFRESH_INTERVAL": {
        "category": "schedule",
        "value_type": "int",
        "min": 0,
        "description": "Seconds between full refreshes of the SharePoint fields (also a "
        "backstop for deletions the delta feed missed); 0 turns them off",
    },
    "PURGE_DELETED_AFTER_DAYS": {
        "category": "schedule",
        "value_type": "int",
        "min": -1,
        "description": "Days to keep a deleted document's content before its blob is released "
        "(0: at the next daily purge; -1: never)",
    },
    "SYNC_DOWNLOAD_TIMEOUT": {
        "category": "downloads",
        "value_type": "int",
        "min": 10,
        "description": "Seconds a file download may take",
    },
    "SYNC_MAX_FILE_SIZE_MB": {
        "category": "downloads",
        "value_type": "int",
        "min": 1,
        "description": "Files larger than this (MB) are skipped",
    },
    "SYNC_VERIFY_QUICKXOR_HASH": {
        "category": "downloads",
        "value_type": "bool",
        "description": "Check each SharePoint download against its QuickXorHash (the hash is "
        "stored either way)",
    },
    "SYNC_EXCLUDE_METADATA_FIELDS": {
        "category": "downloads",
        "value_type": "str",
        "description": "SharePoint fields not to store, comma-separated internal names (e.g. "
        "_ComplianceFlags, MediaServiceOCR)",
    },
}

-- Sources: what the mirror copies documents from, configured on Admin > Sources. The one
-- SharePoint site of config.ini becomes the first source (and its credentials the first
-- credential) at the next start; every existing drive belongs to it.

-- An Entra app registration a SharePoint source signs in with. Several sources may share
-- one, so rotating its secret is one edit.
CREATE TABLE IF NOT EXISTS credential (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    tenant_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    client_secret TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT UNIQUE NOT NULL,        -- fixed once created (clara-ingest's source defaults)
    kind TEXT NOT NULL,              -- sharepoint | folder
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    credential_id INTEGER REFERENCES credential(id),  -- sharepoint
    settings TEXT NOT NULL DEFAULT '{}',              -- JSON: site, library, filters, folder
    last_sync_at TEXT,
    last_error TEXT,
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL
);

-- Each library (or folder root) belongs to the source that found it.
ALTER TABLE drive ADD COLUMN source_id INTEGER REFERENCES source(id);

UPDATE db_metadata SET value = '10' WHERE key = 'schema_version';

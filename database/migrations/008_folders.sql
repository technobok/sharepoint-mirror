-- Folders, keyed by SharePoint item id, so document paths can be rebuilt from the
-- parent chain. Graph's delta feed does not resend a folder's children when the
-- folder is renamed or moved, so a path taken from the feed goes stale.
CREATE TABLE IF NOT EXISTS folder (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sharepoint_item_id TEXT NOT NULL,
    sharepoint_drive_id TEXT NOT NULL,
    parent_item_id TEXT,
    name TEXT NOT NULL,
    path TEXT NOT NULL,
    is_root INTEGER NOT NULL DEFAULT 0,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(sharepoint_item_id, sharepoint_drive_id)
);
CREATE INDEX IF NOT EXISTS idx_folder_drive ON folder(sharepoint_drive_id);

-- The containing folder's item id. Filled in by the next full sync.
ALTER TABLE document ADD COLUMN parent_item_id TEXT;

UPDATE db_metadata SET value = '8' WHERE key = 'schema_version';

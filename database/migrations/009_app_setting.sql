-- Settings an admin edits on Admin > Settings. A row overrides the config.ini value of the
-- same key; rows are seeded from config at startup. The table held only an unused
-- sync_in_progress flag before (the running sync_run is the lock).
DROP TABLE IF EXISTS app_setting;
CREATE TABLE app_setting (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL        -- username, or 'config.ini' when seeded
);

UPDATE db_metadata SET value = '9' WHERE key = 'schema_version';

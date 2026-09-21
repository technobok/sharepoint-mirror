-- Record when a document was soft-deleted, so blobs can be purged after a
-- retention window and deletions can be reported.
ALTER TABLE document ADD COLUMN deleted_at TEXT;

-- Existing soft-deleted rows have no recorded deletion time; use updated_at as
-- the best available approximation so they become eligible for purge.
UPDATE document SET deleted_at = updated_at WHERE is_deleted = 1 AND deleted_at IS NULL;

UPDATE db_metadata SET value = '7' WHERE key = 'schema_version';
